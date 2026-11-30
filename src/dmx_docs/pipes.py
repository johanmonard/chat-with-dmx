"""Named-pipe transport of the central server: colleagues reach \\\\<server>\\pipe\\dmx-docs-<world> over
Windows file sharing, which already signs them in (Kerberos). One connection = one line-based session
(UTF-8 JSON lines ending in "\\n"); the caller is read from the client's Windows token after the first
line, and read again on the same handle when the user of the connection asks (Connection.refresh).

How blocking I/O meets anyio: every pipe instance is overlapped. Each wait (connect, read a line, write
a line, identify) runs in a worker thread taken from this server's own CapacityLimiter (never anyio's
default one, so idle connections parked in a read cannot starve the process). The thread waits on the
operation's event and on the pipe's close event. Cancelling an operation abandons the thread and sets
the close event: the thread cancels its I/O (CancelIoEx) and returns at once, and the pipe is closed
once no thread uses it any more. Cancelling serve_pipe therefore closes every connection promptly.

Logs name events, pipes and error types; never line contents or tokens.
"""

from __future__ import annotations

import ctypes
import functools
import json
import logging
import os
import threading
import time
from ctypes import wintypes
from typing import Awaitable, Callable

import anyio

from .access import Caller
from .signin import CallerCache, caller_from_token

log = logging.getLogger("dmx_docs.pipes")

REFUSED = "Your Windows account is not accepted by the dmx server."

PIPE_PREFIX = "\\\\.\\pipe\\"
BUFFER_BYTES = 64 * 1024          # pipe buffer each way, and the read chunk
# A longer line from a client closes its connection. Only lines read from clients are capped: a client sends
# small requests, while the server's own lines (an 8 MB export marker) are written whatever their length.
MAX_LINE_BYTES = 1024 * 1024
CLOSE_WAIT_SECONDS = 3            # closing waits this long for its threads to leave the handle

FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
FILE_ALL_ACCESS = 0x001F01FF
# Read and write data, attributes, extended attributes, read permissions, synchronize: what a client
# opening with GENERIC_READ | GENERIC_WRITE needs, never FILE_CREATE_PIPE_INSTANCE (0x4). Same rights as
# .NET's PipeAccessRights.ReadWrite used by the 2026-11-30 proof of concept.
CLIENT_ACCESS = 0x1 | 0x2 | 0x8 | 0x10 | 0x80 | 0x100 | 0x20000 | 0x100000

_ANONYMOUS = "S-1-5-7"
_AUTHENTICATED_USERS = "S-1-5-11"
_SYSTEM = "S-1-5-18"

ERROR_ACCESS_DENIED = 5
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_PIPE_NOT_CONNECTED = 233
ERROR_PIPE_CONNECTED = 535
ERROR_OPERATION_ABORTED = 995
_ENDED = {ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_PIPE_NOT_CONNECTED, ERROR_OPERATION_ABORTED}


@functools.cache
def _cancel_io_ex():
    fn = ctypes.WinDLL("kernel32").CancelIoEx      # not in pywin32's win32file
    fn.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    fn.restype = wintypes.BOOL
    return fn


def _cancel_io(handle) -> None:
    """CancelIoEx(handle, NULL): cancels every pending I/O on the handle, issued by any thread."""
    _cancel_io_ex()(int(handle), None)


class _Closed(Exception):
    """The pipe was closed while an operation waited."""


class _LineTooLong(Exception):
    pass


def error_line(request_line: str, message: str) -> str:
    """A JSON-RPC error answering the request on that line (its id; null when it has none or is not JSON)."""
    try:
        request = json.loads(request_line)
    except ValueError:
        request = None
    rid = request.get("id") if isinstance(request, dict) else None
    if isinstance(rid, bool) or not isinstance(rid, (str, int, float)):
        rid = None
    return json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": message}},
                      ensure_ascii=False, separators=(",", ":"))


def pipe_security():
    """Who may open the pipe: Authenticated Users read and write (no new instances), SYSTEM and this
    process's own account full control, Anonymous denied."""
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        me = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    sid = win32security.ConvertStringSidToSid
    dacl = win32security.ACL()
    dacl.AddAccessDeniedAce(win32security.ACL_REVISION, FILE_ALL_ACCESS, sid(_ANONYMOUS))
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, CLIENT_ACCESS, sid(_AUTHENTICATED_USERS))
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, FILE_ALL_ACCESS, sid(_SYSTEM))
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, FILE_ALL_ACCESS, me)
    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(1, dacl, 0)
    sa = win32security.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    sa.bInheritHandle = False
    return sa


def token_identify(admins: list[str], domain_sid: str | None, cache: CallerCache) -> Callable[[int], Caller]:
    """identify(handle): the caller of the pipe client's Windows token. The token is read while
    impersonating (identification level is enough), the thread reverts at once, and only then are
    names looked up (they fail while impersonating at identification level). Raises when refused."""
    import win32api
    import win32security

    def identify(handle: int) -> Caller:
        win32security.ImpersonateNamedPipeClient(handle)
        try:
            token = win32security.OpenThreadToken(win32api.GetCurrentThread(), win32security.TOKEN_QUERY, True)
        finally:
            _revert_or_exit()
        try:
            return caller_from_token(token, admins, domain_sid, cache)
        finally:
            token.Close()
    return identify


def _revert_or_exit() -> None:
    """RevertToSelf, or the end of the process: a worker thread must never go back to the pool while it
    still impersonates a client (the scheduled task restarts the server)."""
    import win32security

    try:
        win32security.RevertToSelf()
    except BaseException as e:
        # (stream and file handlers flush each record: the line is written before the process ends)
        log.critical("could not stop impersonating a pipe client (%s): the server stops", type(e).__name__)
        os._exit(1)


class _Pipe:
    """One overlapped server instance of the named pipe. Blocking waits run in worker threads of the
    server's limiter; cancelling one of them closes the pipe."""

    def __init__(self, path: str, max_instances: int, security, first: bool, limiter: anyio.CapacityLimiter):
        import win32event
        import win32file
        import win32pipe

        flags = win32pipe.PIPE_ACCESS_DUPLEX | win32file.FILE_FLAG_OVERLAPPED
        if first:
            flags |= FILE_FLAG_FIRST_PIPE_INSTANCE
        self.handle = win32pipe.CreateNamedPipe(
            path, flags, win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT,
            max_instances, BUFFER_BYTES, BUFFER_BYTES, 0, security)
        self._limiter = limiter
        self._close_event = win32event.CreateEvent(None, True, False, None)
        self._read_event = win32event.CreateEvent(None, True, False, None)
        self._write_event = win32event.CreateEvent(None, True, False, None)
        self._buffer = bytearray()
        self._scanned = 0             # bytes of _buffer already known to hold no "\n"
        self._ended = False
        self._lock = threading.Lock()
        self._inflight = 0
        self._closing = False
        self._closed = False

    # --- in worker threads -------------------------------------------------------------------------

    def _wait(self, ov) -> int:
        """Waits for the overlapped operation or the close event; the byte count, or _Closed."""
        import pywintypes
        import win32event
        import win32file

        r = win32event.WaitForMultipleObjects([ov.hEvent, self._close_event], False, win32event.INFINITE)
        if r != win32event.WAIT_OBJECT_0:
            _cancel_io(self.handle)
        try:
            n = win32file.GetOverlappedResult(self.handle, ov, True)
        except pywintypes.error as e:
            if e.winerror == ERROR_OPERATION_ABORTED:
                raise _Closed from None
            raise
        if r != win32event.WAIT_OBJECT_0:
            raise _Closed
        return n

    def _overlapped(self, event):
        import pywintypes
        import win32event

        win32event.ResetEvent(event)
        ov = pywintypes.OVERLAPPED()
        ov.hEvent = event
        return ov

    def _connect(self) -> bool:
        """Waits for a client; False when the client left before it was connected."""
        import pywintypes
        import win32pipe

        ov = self._overlapped(self._read_event)
        try:
            hr = win32pipe.ConnectNamedPipe(self.handle, ov)
        except pywintypes.error as e:
            if e.winerror == ERROR_NO_DATA:
                return False
            raise
        if hr == ERROR_PIPE_CONNECTED:
            return True
        self._wait(ov)
        return True

    def _read_line(self) -> bytes | None:
        import pywintypes
        import win32file

        while True:
            i = self._buffer.find(b"\n", self._scanned)
            if i >= 0:
                line = bytes(self._buffer[:i])
                del self._buffer[:i + 1]
                self._scanned = 0
                return line
            self._scanned = len(self._buffer)
            if len(self._buffer) > MAX_LINE_BYTES:
                raise _LineTooLong
            if self._ended:
                if not self._buffer:
                    return None
                line = bytes(self._buffer)
                self._buffer.clear()
                self._scanned = 0
                return line
            ov = self._overlapped(self._read_event)
            chunk = win32file.AllocateReadBuffer(BUFFER_BYTES)
            try:
                win32file.ReadFile(self.handle, chunk, ov)
                n = self._wait(ov)
            except pywintypes.error as e:
                if e.winerror not in _ENDED:
                    raise
                self._ended = True
                continue
            self._buffer += chunk[:n]

    def _write(self, data: bytes) -> None:
        import win32file

        view = memoryview(data)
        while view:
            ov = self._overlapped(self._write_event)
            win32file.WriteFile(self.handle, view, ov)
            n = self._wait(ov)
            view = view[n:]

    def _tracked(self, fn, *args):
        def run():
            with self._lock:
                if self._closing:
                    raise _Closed
                self._inflight += 1
            try:
                return fn(*args)
            finally:
                with self._lock:
                    self._inflight -= 1
        return run

    # --- in the event loop -------------------------------------------------------------------------

    def _stop(self) -> None:
        """No new operation starts; the waiting ones cancel their I/O and return."""
        import win32event

        with self._lock:
            self._closing = True
        win32event.SetEvent(self._close_event)

    async def run(self, fn, *args):
        """fn(*args) in a worker thread of the server's limiter. Cancelling stops the pipe (an
        interrupted line cannot be resumed): the thread is abandoned and leaves its wait at once."""
        try:
            return await anyio.to_thread.run_sync(self._tracked(fn, *args), limiter=self._limiter,
                                                  abandon_on_cancel=True)
        except anyio.get_cancelled_exc_class():
            self._stop()
            raise

    async def connect(self) -> bool:
        return await self.run(self._connect)

    async def read_line(self, name: str) -> str | None:
        """The next line without its "\\n"; None at end of pipe or once closed."""
        import pywintypes

        try:
            line = await self.run(self._read_line)
        except _Closed:
            return None
        except _LineTooLong:
            log.warning("closed a connection on %s: a line longer than %d bytes", name, MAX_LINE_BYTES)
            await self.aclose()
            return None
        except pywintypes.error as e:
            log.warning("closed a connection on %s: read failed (error %s)", name, e.winerror)
            await self.aclose()
            return None
        return None if line is None else line.decode("utf-8", errors="replace")

    async def write(self, data: bytes) -> None:
        import pywintypes

        try:
            await self.run(self._write, data)
        except (_Closed, pywintypes.error):
            raise anyio.BrokenResourceError from None

    async def aclose(self) -> None:
        """Ends the connection: pending waits are cancelled, then the handle is closed (the client reads
        what was already written, then end of pipe). Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._stop()
        with anyio.CancelScope(shield=True):
            deadline = anyio.current_time() + CLOSE_WAIT_SECONDS
            while self._inflight and anyio.current_time() < deadline:
                await anyio.sleep(0.005)
        if self._inflight:
            log.warning("closing a pipe instance still used by a worker thread")
        self.handle.Close()
        # A thread still in a wait keeps using the events: they are then left open, and pywin32 closes each
        # handle when its last reference (this pipe object) is garbage collected.
        if not self._inflight:
            for event in (self._close_event, self._read_event, self._write_event):
                event.Close()


def _now() -> float:
    """The clock of Connection.refresh (tests replace it)."""
    return time.monotonic()


class Connection:
    """One client connection: its caller and its lines. The caller is identified when the connection is
    accepted and again by refresh(); cancelling receive_line or send_line closes the connection."""

    def __init__(self, pipe: _Pipe, name: str, caller: Caller, first_line: str,
                 identify: Callable[[int], Caller] | None = None, clock: Callable[[], float] | None = None):
        self.caller = caller
        self.first_line = first_line
        self._pipe = pipe
        self._name = name
        self._identify = identify
        self._clock = clock or _now
        self.identified_at = self._clock()
        self.refused = False          # a new identification was refused: the connection must close
        self._first_pending = True
        self._receiving = anyio.Lock()
        self._sending = anyio.Lock()
        self._identifying = anyio.Lock()

    async def refresh(self, max_age: float) -> Caller:
        """The caller, identified again on this connection's handle (the identify it was accepted with, in
        a thread of this server's own limiter) when its last identification is max_age seconds old or
        more; the new caller replaces the old one. A group change or a disabled account is thus seen
        within max_age (plus the CallerCache's own time). Raises signin.Refused when the new
        identification is refused or fails: the caller is then None and the connection must be closed."""
        from .signin import Refused

        async with self._identifying:   # concurrent calls of one connection identify it once
            if self.refused:
                raise Refused("refused at an earlier sign-in")
            if self._identify is None or self._clock() - self.identified_at < max_age:
                return self.caller
            try:
                # Shielded: a cancelled tool call must not close the pipe (_Pipe.run stops it when
                # cancelled); identify takes the time of one token read and its name lookups.
                with anyio.CancelScope(shield=True):
                    caller = await self._pipe.run(self._identify, int(self._pipe.handle))
            except Exception as e:
                log.warning("refused a connection on %s at its new sign-in: %s", self._name, _reason(e))
                self.caller, self.refused = None, True
                raise Refused(_reason(e)) from None
            self.caller, self.identified_at = caller, self._clock()
            return caller

    async def receive_line(self) -> str | None:
        """The next line (the first call returns first_line); None at end of the connection."""
        async with self._receiving:
            if self._first_pending:
                self._first_pending = False
                return self.first_line
            return await self._pipe.read_line(self._name)

    async def send_line(self, line: str) -> None:
        """Writes the line and "\\n" (UTF-8); anyio.BrokenResourceError once the connection is gone."""
        async with self._sending:
            await self._pipe.write(line.encode("utf-8") + b"\n")

    async def aclose(self) -> None:
        await self._pipe.aclose()


def _reason(e: BaseException) -> str:
    """Why an identification failed, for the log: the policy's own text, else the error type."""
    from .signin import Refused

    if isinstance(e, Refused):
        return str(e)
    code = getattr(e, "winerror", None)
    return f"{type(e).__name__} (error {code})" if code is not None else type(e).__name__


async def serve_pipe(name: str, handler: Callable[[Connection], Awaitable[None]],
                     identify: Callable[[int], Caller], *, max_connections: int = 50,
                     first_line_seconds: float = 30, task_status=anyio.TASK_STATUS_IGNORED) -> None:
    """Serves \\\\.\\pipe\\<name> until cancelled: each connection's first line is awaited (at most
    first_line_seconds), its caller identified, then handler(connection) runs; the connection is closed
    when the handler returns. A refused or failed identification answers the first line with one
    JSON-RPC error (REFUSED) and closes. At most max_connections at a time: a client over the limit
    finds the pipe busy. RuntimeError when another process already serves the name."""
    import pywintypes

    path = PIPE_PREFIX + name
    security = pipe_security()
    # a read, a write and a new identification (Connection.refresh) per connection, and the accept
    limiter = anyio.CapacityLimiter(3 * max_connections + 2)
    slots = anyio.Semaphore(max_connections)
    alive = 0
    full = False      # every connection was in use (logged once, until one is free again)

    def create() -> _Pipe:
        # With no instance of ours alive, the name must not be anyone else's: FIRST_PIPE_INSTANCE.
        try:
            return _Pipe(path, max_connections, security, alive == 0, limiter)
        except pywintypes.error as e:
            if e.winerror == ERROR_ACCESS_DENIED and alive == 0:
                raise RuntimeError(f"the pipe {name} is already served by another process") from None
            raise RuntimeError(f"cannot create the pipe {name} (error {e.winerror})") from None

    async def drop(pipe: _Pipe) -> None:
        nonlocal alive
        await pipe.aclose()
        alive -= 1
        slots.release()

    async def serve_connection(pipe: _Pipe) -> None:
        try:
            first = None
            with anyio.move_on_after(first_line_seconds) as waited:
                first = await pipe.read_line(name)
            if waited.cancelled_caught:
                log.info("closed a connection on %s that sent nothing for %s s", name, first_line_seconds)
                return
            if first is None:
                return
            try:
                caller = await pipe.run(identify, int(pipe.handle))
            except Exception as e:
                log.warning("refused a connection on %s: %s", name, _reason(e))
                try:
                    await pipe.write((error_line(first, REFUSED) + "\n").encode("utf-8"))
                except anyio.BrokenResourceError:
                    pass
                return
            await handler(Connection(pipe, name, caller, first, identify))
        except anyio.BrokenResourceError:
            pass
        except Exception as e:
            log.error("a connection on %s failed: %s", name, type(e).__name__)
        finally:
            await drop(pipe)

    async def new_instance() -> _Pipe:
        nonlocal alive, full
        if slots.value == 0 and not full:   # logged on the transitions only, never once per client
            full = True
            log.warning("%s: all %d connections are in use", name, max_connections)
        await slots.acquire()
        if full:
            full = False
            log.info("%s: a connection is free again", name)
        try:
            pipe = create()
        except BaseException:
            slots.release()
            raise
        alive += 1
        return pipe

    pipe = await new_instance()      # before the task group: a taken name raises RuntimeError itself
    log.info("serving %s (at most %d connections)", path, max_connections)
    task_status.started()
    async with anyio.create_task_group() as tg:
        while True:
            if pipe is None:
                pipe = await new_instance()
            try:
                connected = await pipe.connect()
            except pywintypes.error as e:
                log.warning("waiting for a client on %s failed (error %s)", name, e.winerror)
                connected = False
            except BaseException:
                await drop(pipe)
                raise
            if connected:
                tg.start_soon(serve_connection, pipe)
                pipe = None
                continue
            await drop(pipe)
            pipe = None
            await anyio.sleep(0.05)      # a client that left early, or a failing wait: never spin
