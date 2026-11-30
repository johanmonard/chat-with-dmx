"""Named-pipe transport of the central server: lines both ways, one Windows identity per connection,
limits, refusal, shutdown. Each test serves its own pipe name (dmx-test-<uuid>) from a blocking portal
and talks to it as a plain Win32 client."""

import functools
import json
import threading
import time
import uuid
from contextlib import contextmanager

import anyio
import pytest
from anyio.from_thread import start_blocking_portal

from dmx_docs import pipes
from dmx_docs.access import Caller
from dmx_docs.signin import CallerCache, Refused, primary_domain_sid

pywintypes = pytest.importorskip("pywintypes")
import win32file  # noqa: E402
import win32pipe  # noqa: E402

A = Caller(frozenset({"S-1-5-21-1-2-3-1001"}), label="DMX\\a")
B = Caller(frozenset({"S-1-5-21-1-2-3-1002"}), label="DMX\\b")

SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_IDENTIFICATION = 0x00010000


@pytest.fixture(autouse=True)
def _no_thread_left_behind():
    before = set(threading.enumerate())
    yield
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        extra = [t for t in threading.enumerate() if t not in before and t.is_alive()]
        if not extra:
            return
        time.sleep(0.05)
    pytest.fail(f"threads left behind: {[t.name for t in extra]}")


def fake_identify(*callers):
    """Gives the callers in connection order (identify is called once per connection)."""
    lock = threading.Lock()
    queue = list(callers)

    def identify(handle):
        with lock:
            return queue.pop(0)
    return identify


async def echo(conn):
    while (line := await conn.receive_line()) is not None:
        await conn.send_line(line)


class Client:
    def __init__(self, name, identification=False, wait=5.0):
        flags = SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION if identification else 0
        deadline = time.monotonic() + wait
        while True:
            try:
                self.h = win32file.CreateFile(rf"\\.\pipe\{name}", win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                                              0, None, win32file.OPEN_EXISTING, flags, None)
                break
            except pywintypes.error as e:
                if e.winerror not in (2, 231) or time.monotonic() > deadline:
                    raise
                time.sleep(0.02)
        self.buf = b""

    def send(self, line):
        win32file.WriteFile(self.h, (line + "\n").encode("utf-8"))

    def read_line(self, timeout=10.0):
        """The next line, or None at end of pipe; fails after `timeout` (a test must never hang)."""
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            try:
                _data, avail, _left = win32pipe.PeekNamedPipe(self.h, 0)
                if avail:
                    _hr, data = win32file.ReadFile(self.h, avail)
                    self.buf += data
                    continue
            except pywintypes.error as e:
                if e.winerror in (109, 232, 233):
                    return None
                raise
            if time.monotonic() > deadline:
                raise TimeoutError("no line from the server")
            time.sleep(0.005)
        line, _, self.buf = self.buf.partition(b"\n")
        return line.decode("utf-8")

    def close(self):
        self.h.Close()


class Server:
    def __init__(self, portal, name, future, done):
        self.portal, self.name, self.future, self.done = portal, name, future, done

    def stop(self):
        self.future.cancel()
        return self.done.wait(5)


@contextmanager
def serving(handler=echo, identify=None, **kw):
    name = f"dmx-test-{uuid.uuid4().hex}"
    done = threading.Event()
    identify = identify or (lambda handle: A)

    async def run(*, task_status=anyio.TASK_STATUS_IGNORED):
        try:
            await pipes.serve_pipe(name, handler, identify, task_status=task_status, **kw)
        finally:
            done.set()

    with start_blocking_portal() as portal:
        future, _ = portal.start_task(run)
        server = Server(portal, name, future, done)
        try:
            yield server
        finally:
            assert server.stop(), "serve_pipe did not return within 5 s"


def test_a_line_round_trips():
    with serving() as s:
        c = Client(s.name)
        c.send('{"id":1}')
        assert c.read_line() == '{"id":1}'
        c.close()


def test_french_text_round_trips():
    with serving() as s:
        c = Client(s.name)
        c.send("Préhenseur à ventouses — été")
        assert c.read_line() == "Préhenseur à ventouses — été"
        c.close()


def test_the_server_sends_an_8_mb_line():
    line = ("0123456789abcdef" * 64) * (8 * 1024 + 1)   # 8 MB + 1 KB: an export marker, server to client

    async def export(conn):
        while await conn.receive_line() is not None:
            await conn.send_line(line)

    with serving(export) as s:
        c = Client(s.name)
        c.send('{"id":1}')
        assert c.read_line(timeout=60) == line
        c.close()


def test_a_client_line_over_1_mb_closes_the_connection(caplog):
    caplog.set_level("WARNING", logger="dmx_docs.pipes")
    assert pipes.MAX_LINE_BYTES == 1024 * 1024
    with serving() as s:
        c = Client(s.name)
        c.send("x" * (pipes.MAX_LINE_BYTES - 1))   # just under the cap: answered
        assert c.read_line(timeout=30) == "x" * (pipes.MAX_LINE_BYTES - 1)
        try:
            c.send("y" * (2 * pipes.MAX_LINE_BYTES))
        except pywintypes.error as e:            # the server closed the pipe while the line was written
            assert e.winerror in (109, 232, 233)
        assert c.read_line(timeout=30) is None
        c.close()
    assert f"a line longer than {pipes.MAX_LINE_BYTES} bytes" in caplog.text


def test_the_real_identity_is_this_process_user():
    domain = primary_domain_sid()
    if domain is None:
        pytest.skip("this machine is not in an AD domain")

    async def who(conn):
        while await conn.receive_line() is not None:
            await conn.send_line(conn.caller.label)

    with serving(who, pipes.token_identify([], domain, CallerCache(300))) as s:
        c = Client(s.name, identification=True)   # as the relay: the server may identify, never act as us
        c.send('{"id":1}')
        assert c.read_line() == Caller.from_token([]).label
        c.close()


def test_the_real_identity_is_read_again_on_the_same_handle():
    domain = primary_domain_sid()
    if domain is None:
        pytest.skip("this machine is not in an AD domain")

    async def who(conn):
        while await conn.receive_line() is not None:
            await conn.send_line((await conn.refresh(0)).label)   # max_age 0: every line identifies again

    with serving(who, pipes.token_identify([], domain, CallerCache(0))) as s:
        c = Client(s.name, identification=True)
        for i in range(3):
            c.send(f'{{"id":{i}}}')
            assert c.read_line() == Caller.from_token([]).label
        c.close()


def test_refresh_identifies_again_on_the_same_handle_only_when_old_enough():
    handles = []

    def identify(handle):
        handles.append(handle)
        return (A, B)[min(len(handles), 2) - 1]

    async def who(conn):
        while (line := await conn.receive_line()) is not None:
            await conn.send_line((await conn.refresh(float(line))).label)

    with serving(who, identify) as s:
        c = Client(s.name)
        c.send("300")                     # just identified: nothing to do
        assert c.read_line() == "DMX\\a"
        c.send("0")                       # identified again: B from now on
        assert c.read_line() == "DMX\\b"
        c.send("300")
        assert c.read_line() == "DMX\\b"
        c.close()
    assert len(handles) == 2 and handles[0] == handles[1]


def test_a_refused_refresh_raises_and_stays_refused(caplog):
    calls = []

    def identify(handle):
        calls.append(handle)
        if len(calls) > 1:
            raise Refused("not an account of the AD domain")
        return A

    async def who(conn):
        while await conn.receive_line() is not None:
            try:
                await conn.refresh(0)
                await conn.send_line("ok")
            except Refused:
                await conn.send_line(f"refused {conn.caller} {conn.refused}")

    with serving(who, identify) as s:
        c = Client(s.name)
        c.send("1")
        assert c.read_line() == "refused None True"
        c.send("2")
        assert c.read_line() == "refused None True"   # without asking identify again
        c.close()
    assert len(calls) == 2
    assert "at its new sign-in: not an account of the AD domain" in caplog.text


def test_two_connections_each_keep_their_own_caller():
    async def who(conn):
        while (line := await conn.receive_line()) is not None:
            await conn.send_line(f"{conn.caller.label} {line}")

    with serving(who, fake_identify(A, B)) as s:
        a = Client(s.name)
        a.send("0")
        assert a.read_line() == "DMX\\a 0"
        b = Client(s.name)
        b.send("0")
        assert b.read_line() == "DMX\\b 0"
        for i in range(1, 11):
            a.send(str(i))
            b.send(str(i))
            assert b.read_line() == f"DMX\\b {i}"
            assert a.read_line() == f"DMX\\a {i}"
        a.close()
        b.close()


def test_idle_connections_do_not_block_a_new_one():
    with serving(max_connections=60) as s:
        idle = []
        for i in range(45):
            c = Client(s.name)
            c.send(str(i))
            assert c.read_line() == str(i)
            idle.append(c)
        start = time.monotonic()
        c = Client(s.name)
        c.send("new")
        assert c.read_line(timeout=5) == "new"
        assert time.monotonic() - start < 5
        for c in [*idle, c]:
            c.close()


def test_a_refused_identity_gets_one_error_and_the_connection_closes():
    called = []

    async def handler(conn):
        called.append(conn)

    def refuse(handle):
        raise Refused("x")

    with serving(handler, refuse) as s:
        c = Client(s.name)
        c.send('{"jsonrpc":"2.0","id":7,"method":"initialize"}')
        assert json.loads(c.read_line()) == {"jsonrpc": "2.0", "id": 7,
                                             "error": {"code": -32000, "message": pipes.REFUSED}}
        assert c.read_line() is None
        c.close()
    assert called == []


def test_a_failing_identity_is_a_refusal_too():
    def broken(handle):
        raise OSError("lookup failed")

    with serving(echo, broken) as s:
        c = Client(s.name)
        c.send('{"jsonrpc":"2.0","method":"notifications/initialized"}')
        assert json.loads(c.read_line()) == {"jsonrpc": "2.0", "id": None,
                                             "error": {"code": -32000, "message": pipes.REFUSED}}
        assert c.read_line() is None
        c.close()


def test_a_silent_client_is_closed_after_the_first_line_timeout():
    with serving(first_line_seconds=0.5, max_connections=1) as s:
        silent = Client(s.name)
        assert silent.read_line(timeout=5) is None
        silent.close()
        c = Client(s.name)
        c.send("after")
        assert c.read_line() == "after"
        c.close()


def test_a_second_server_on_the_same_name_does_not_start():
    with serving() as s:
        with pytest.raises(RuntimeError, match=s.name):
            s.portal.start_task(functools.partial(pipes.serve_pipe, s.name, echo, lambda handle: A))


def test_over_max_connections_the_client_gets_busy():
    with serving(max_connections=2) as s:
        first, second = Client(s.name), Client(s.name)
        for c in (first, second):
            c.send("x")
            assert c.read_line() == "x"
        with pytest.raises(pywintypes.error) as e:
            Client(s.name, wait=0)
        assert e.value.winerror == 231
        first.close()
        second.close()


def _pipe_messages(caplog, name, n, timeout=10.0):
    """The dmx_docs.pipes records naming the pipe `name`, once there are n of them (or the timeout)."""
    deadline = time.monotonic() + timeout
    while True:
        found = [(r.levelname, r.getMessage()) for r in caplog.records
                 if r.name == "dmx_docs.pipes" and r.getMessage().startswith(name + ":")]
        if len(found) >= n or time.monotonic() > deadline:
            return found
        time.sleep(0.02)


def test_a_full_pipe_is_logged_once_and_again_when_a_connection_frees(caplog):
    caplog.set_level("INFO", logger="dmx_docs.pipes")
    with serving(max_connections=2) as s:
        full = ("WARNING", f"{s.name}: all 2 connections are in use")
        free = ("INFO", f"{s.name}: a connection is free again")
        a, b = Client(s.name), Client(s.name)
        for c in (a, b):
            c.send("x")
            assert c.read_line() == "x"
        for _ in range(3):                       # refused clients while full: no new line each time
            with pytest.raises(pywintypes.error):
                Client(s.name, wait=0)
        assert _pipe_messages(caplog, s.name, 1) == [full]
        a.close()
        assert _pipe_messages(caplog, s.name, 2) == [full, free]
        c = Client(s.name)
        c.send("y")
        assert c.read_line() == "y"
        assert _pipe_messages(caplog, s.name, 3) == [full, free, full]
        time.sleep(0.2)
        assert _pipe_messages(caplog, s.name, 3, timeout=0) == [full, free, full]   # nothing more
        b.close()
        c.close()


def test_a_failing_revert_to_self_ends_the_process(monkeypatch, caplog):
    import os

    import win32security

    real_revert = win32security.RevertToSelf
    exits = []

    class Exited(Exception):
        pass

    def broken_revert():
        real_revert()             # the test's worker thread really stops impersonating
        raise pywintypes.error(5, "RevertToSelf", "Access is denied.")

    def fake_exit(code):
        exits.append(code)
        raise Exited              # os._exit never returns

    monkeypatch.setattr(win32security, "RevertToSelf", broken_revert)
    monkeypatch.setattr(os, "_exit", fake_exit)
    with serving(echo, pipes.token_identify([], None, CallerCache(300))) as s:
        c = Client(s.name, identification=True)
        c.send('{"jsonrpc":"2.0","id":1,"method":"initialize"}')
        assert json.loads(c.read_line())["error"]["message"] == pipes.REFUSED
        c.close()
    assert exits == [1]
    critical = [r for r in caplog.records if r.name == "dmx_docs.pipes" and r.levelname == "CRITICAL"]
    assert len(critical) == 1 and "could not stop impersonating" in critical[0].getMessage()


def test_pipe_security_allows_read_write_only_and_denies_anonymous():
    import win32security

    dacl = pipes.pipe_security().SECURITY_DESCRIPTOR.GetSecurityDescriptorDacl()
    aces = []
    for i in range(dacl.GetAceCount()):
        (ace_type, _flags), mask, sid = dacl.GetAce(i)
        aces.append((ace_type, mask, win32security.ConvertSidToStringSid(sid)))
    users = [mask for t, mask, sid in aces if sid == "S-1-5-11" and t == win32security.ACCESS_ALLOWED_ACE_TYPE]
    assert len(users) == 1
    assert users[0] & 0x1 and users[0] & 0x2 and not users[0] & 0x4
    assert any(t == win32security.ACCESS_DENIED_ACE_TYPE and sid == "S-1-5-7" for t, _m, sid in aces)


def test_cancelling_the_server_closes_its_connections():
    with serving() as s:
        c = Client(s.name)
        c.send("x")
        assert c.read_line() == "x"
        start = time.monotonic()
        assert s.stop()
        assert time.monotonic() - start < 5
        assert c.read_line(timeout=5) is None
        c.close()


def test_logs_never_contain_the_line_contents(caplog):
    caplog.set_level("DEBUG")
    secret = "SECRET-7f3a9c"
    with serving() as s:
        c = Client(s.name)
        c.send(f'{{"id":1,"q":"{secret}"}}')
        assert secret in c.read_line()
        c.close()

    def refuse(handle):
        raise Refused("x")

    with serving(echo, refuse) as s:
        c = Client(s.name)
        c.send(f'{{"id":2,"q":"{secret}"}}')
        assert c.read_line() is not None
        c.close()
    assert secret not in caplog.text


def test_error_line_answers_the_request_id():
    assert json.loads(pipes.error_line('{"jsonrpc":"2.0","id":"a1","method":"x"}', "m")) == {
        "jsonrpc": "2.0", "id": "a1", "error": {"code": -32000, "message": "m"}}
    assert json.loads(pipes.error_line("not json", "m"))["id"] is None
