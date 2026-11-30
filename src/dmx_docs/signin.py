"""Sign-in policy of the central server, independent of the transport: which Windows logins may read
(accounts of this machine's AD domain, no anonymous or Guest login) and the cache of their callers.

Logs name outcomes, never tokens.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Callable

from .access import Caller

log = logging.getLogger("dmx_docs.signin")

MAX_CALLERS = 1024        # cached callers; beyond it the least recently signed in is dropped

_ANONYMOUS = "S-1-5-7"
_AUTHENTICATED_USERS = "S-1-5-11"
_GUESTS = "S-1-5-32-546"


class Refused(Exception):
    """The login is not signed in; the text says why (for the log, never a token)."""


def primary_domain_sid() -> str | None:
    """SID of the AD domain this machine is joined to, from the local LSA (no domain controller needed);
    None for a workgroup machine or when the LSA cannot be read."""
    import win32security

    try:
        policy = win32security.LsaOpenPolicy(None, win32security.POLICY_VIEW_LOCAL_INFORMATION)
        try:
            _name, sid = win32security.LsaQueryInformationPolicy(
                policy, win32security.PolicyPrimaryDomainInformation)
        finally:
            win32security.LsaClose(policy)
    except Exception as e:
        log.warning("cannot read this machine's AD domain: %s", type(e).__name__)
        return None
    return win32security.ConvertSidToStringSid(sid) if sid is not None else None


def signed_in_user(token, domain_sid: str) -> str:
    """The user SID of a completed login's token. Only accounts of the machine's AD domain sign in:
    a local account of this machine (or another domain's) cannot read the file server, so it must not
    read here either. NTLM also completes an anonymous login (a Type-3 with empty fields) and may map
    a failed one to Guest; neither is a sign-in here. Windows puts Authenticated Users in every token
    except anonymous and Guest ones, so it is required."""
    import win32security

    sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
    if sid == _ANONYMOUS:
        raise Refused("anonymous login")
    if not sid.startswith("S-1-5-21-") or sid.rpartition("-")[0] != domain_sid:
        raise Refused("not an account of the AD domain")
    if sid.startswith("S-1-5-21-") and sid.rpartition("-")[2] == "501":
        raise Refused("guest login")
    groups = {win32security.ConvertSidToStringSid(g): attrs
              for g, attrs in win32security.GetTokenInformation(token, win32security.TokenGroups)}
    if not groups.get(_AUTHENTICATED_USERS, 0) & win32security.SE_GROUP_ENABLED:
        raise Refused("login is not an authenticated user")
    if _GUESTS in groups:
        raise Refused("guest login")
    return sid


def allowed_domain(configured: str | None) -> str | None:
    """The AD domain SID whose accounts sign in: the configured one, else this machine's primary domain.
    None (no domain known) means everyone is refused."""
    return configured or primary_domain_sid()


class CallerCache:
    """Callers by user SID for `seconds`, so their group lookups are not repeated on every sign-in.
    The least recently signed in is dropped beyond max_size. Thread-safe."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic, max_size: int = MAX_CALLERS):
        self.seconds = seconds
        self._clock = clock
        self._max_size = max_size
        self._callers: OrderedDict[str, tuple[float, Caller]] = OrderedDict()  # user SID -> (expiry, caller)
        self._lock = threading.Lock()

    def get(self, sid: str) -> Caller | None:
        now = self._clock()
        with self._lock:
            hit = self._callers.get(sid)
            if hit is None:
                return None
            if hit[0] < now:
                del self._callers[sid]
                return None
            return hit[1]

    def put(self, sid: str, caller: Caller) -> None:
        now = self._clock()
        with self._lock:
            self._callers[sid] = (now + self.seconds, caller)
            self._callers.move_to_end(sid)
            for k in [k for k, (expiry, _c) in self._callers.items() if expiry < now]:
                del self._callers[k]
            while len(self._callers) > self._max_size:
                self._callers.popitem(last=False)


def caller_from_token(token, admins: list[str], domain_sid: str | None, cache: CallerCache) -> Caller:
    """The caller of a login's token: refused unless it is a domain account (see signed_in_user); the
    caller is cached by user SID."""
    if not domain_sid:
        raise Refused("this machine's AD domain is unknown")
    sid = signed_in_user(token, domain_sid)
    caller = cache.get(sid)
    if caller is None:
        caller = Caller.from_token_handle(token, admins)
        cache.put(sid, caller)
    return caller
