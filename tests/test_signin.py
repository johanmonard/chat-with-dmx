"""Sign-in policy (domain accounts only) and caller cache, shared by the central server's transports."""

import pytest

from dmx_docs import signin
from dmx_docs.access import Caller
from dmx_docs.signin import (CallerCache, Refused, allowed_domain, caller_from_token, primary_domain_sid,
                             signed_in_user)

OTHER_DOMAIN = "S-1-5-21-1-2-3"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _process_token():
    import win32api
    import win32con
    import win32security

    return win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)


def _user_sid(token):
    import win32security

    return win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])


def test_cache_returns_the_caller_until_it_expires():
    clock = Clock()
    cache = CallerCache(300, clock=clock)
    c = Caller(frozenset({"S-1-1-0"}))
    cache.put("S-1-5-21-1-2-3-1001", c)
    clock.now += 299
    assert cache.get("S-1-5-21-1-2-3-1001") is c
    clock.now += 2
    assert cache.get("S-1-5-21-1-2-3-1001") is None


def test_cache_is_bounded():
    cache = CallerCache(300, clock=Clock(), max_size=2)
    a, b, c = (Caller(frozenset({x})) for x in ("a", "b", "c"))
    cache.put("1", a)
    cache.put("2", b)
    cache.put("3", c)
    assert cache.get("1") is None
    assert cache.get("2") is b and cache.get("3") is c


def test_allowed_domain_defaults_to_this_machine():
    assert allowed_domain(None) == primary_domain_sid()
    assert allowed_domain("S-1-5-21-9-9-9") == "S-1-5-21-9-9-9"


def test_own_token_is_accepted_in_its_own_domain():
    domain = primary_domain_sid()
    if domain is None:
        pytest.skip("this machine is not in an AD domain")
    token = _process_token()
    assert signed_in_user(token, domain) == _user_sid(token)


def test_own_token_is_refused_for_another_domain():
    with pytest.raises(Refused):
        signed_in_user(_process_token(), OTHER_DOMAIN)


def test_anonymous_token_is_refused():
    import win32api
    import win32con
    import win32process
    import win32security

    win32security.ImpersonateAnonymousToken(win32api.GetCurrentThread())
    try:
        token = win32security.OpenThreadToken(win32api.GetCurrentThread(), win32con.TOKEN_QUERY, True)
    finally:
        win32security.RevertToSelf()
    with pytest.raises(Refused):
        signed_in_user(token, primary_domain_sid() or OTHER_DOMAIN)


def test_no_domain_refuses_everyone():
    with pytest.raises(Refused):
        caller_from_token(_process_token(), [], None, CallerCache(300))


def test_caller_from_token_uses_the_cache(monkeypatch):
    domain = primary_domain_sid()
    if domain is None:
        pytest.skip("this machine is not in an AD domain")
    calls = []

    def fake(token, admins):
        calls.append(1)
        return Caller(frozenset({"S-1-1-0"}), False, "fake")

    monkeypatch.setattr(Caller, "from_token_handle", staticmethod(fake))
    cache = CallerCache(300)
    token = _process_token()
    first = caller_from_token(token, [], domain, cache)
    second = caller_from_token(token, [], domain, cache)
    assert first is second
    assert len(calls) == 1


def test_logs_never_contain_tokens(caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="dmx_docs.signin")
    token = _process_token()
    with pytest.raises(Refused) as refused:
        signed_in_user(token, OTHER_DOMAIN)
    primary_domain_sid()
    allowed_domain(None)
    shown = caplog.text + str(refused.value)
    assert _user_sid(token) not in shown
    assert str(token.handle) not in shown
