"""serve-all: every world on its own named pipe, one MCP session per connection, each tool call
answered with the connection's caller.

The harness runs the real central.serve in a background portal on pipes named dmx-test-<uuid>-<world>,
with an identify that hands out the callers the test asked for, in connection order (sessions are
opened one after the other from the test thread; only their calls run in other threads)."""

import asyncio
import functools
import json
import logging
import re
import socket
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest
from anyio.from_thread import start_blocking_portal

from conftest import make_pdf
from dmx_docs import central, cli, pipes
from dmx_docs.access import KEEP_ALWAYS, AccessPool, AccessStore, Caller
from dmx_docs.config import Config, load_config
from dmx_docs.indexer import run_index
from dmx_docs.signin import Refused
from dmx_docs.store import path_key
from dmx_docs.tools import DocTools

SALES = "S-1-5-21-1-2-3-1101"
ENG = "S-1-5-21-1-2-3-1102"
SALES_CALLER = Caller(frozenset({SALES}) | KEEP_ALWAYS, False, "DMX\\sales")
ENG_CALLER = Caller(frozenset({ENG}) | KEEP_ALWAYS, False, "DMX\\eng")
CALLERS = {"sales": SALES_CALLER, "eng": ENG_CALLER}
REFUSE = "refuse"   # a caller name: identify raises Refused

CONFIG = """\
[index]
data_dir = '{data}'
extensions = ['.pdf']

[embeddings]
model = "hash:256"
query_prefix = ""
passage_prefix = ""

[central]
{central}

[worlds.projects]
profile = "projects"
access = "{projects_access}"
roots = ['{projects}']
register = ""

[worlds.marketing]
profile = "marketing"
access = "acl"
roots = ['{marketing}']
"""


def quiet(*_a, **_k):
    pass


def write_config(base: Path, central_lines: str = "", projects_access: str = "acl") -> Path:
    path = base / "config.toml"
    path.write_text(CONFIG.format(data=(base / "data").as_posix(), central=central_lines,
                                  projects_access=projects_access, projects=(base / "P").as_posix(),
                                  marketing=(base / "M").as_posix()), encoding="utf-8")
    return path


@pytest.fixture
def two_worlds(tmp_path):
    """config.toml with two acl worlds. projects: A\\0_Vente\\Offre A.pdf (readable by SALES) and
    B\\3_Mecanique\\Plan B.pdf (readable by ENG). marketing: Brochures\\Paloma brochure.pdf (both)."""
    docs = {
        "projects": [("A/0_Vente", "Offre A.pdf", "Offre A: prix 100000 CHF palette", 1),
                     ("B/3_Mecanique", "Plan B.pdf", "Plan B: prix du préhenseur palette", 2)],
        "marketing": [("Brochures", "Paloma brochure.pdf", "Paloma brochure: palette robot", 3)],
    }
    roots = {"projects": tmp_path / "P", "marketing": tmp_path / "M"}
    path = write_config(tmp_path)
    for world, files in docs.items():
        folder_rules = {}
        for sub, name, text, rule in files:
            d = roots[world] / sub
            d.mkdir(parents=True)
            make_pdf(str(d / name), [text])
            folder_rules[path_key(str(d))] = rule
        cfg = load_config(path, world=world)
        run_index(cfg, progress=quiet)
        AccessStore.write(cfg.access_path, rules={}, folder_rules=folder_rules,
                          rule_sets={1: (frozenset({SALES}), frozenset()), 2: (frozenset({ENG}), frozenset()),
                                     3: (frozenset({SALES, ENG}), frozenset())},
                          errors={}, names={}, version="v1")
    return path


# --- the harness: a pipe client, an MCP session, the server in a portal ------------------------------

class PipeClient:
    """A plain Win32 client of \\\\.\\pipe\\<name> (waits while no instance is free)."""

    def __init__(self, name, wait=5.0):
        import pywintypes
        import win32file

        deadline = time.monotonic() + wait
        while True:
            try:
                self.h = win32file.CreateFile(rf"\\.\pipe\{name}", win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                                              0, None, win32file.OPEN_EXISTING, 0, None)
                break
            except pywintypes.error as e:
                if e.winerror not in (2, 231) or time.monotonic() > deadline:
                    raise
                time.sleep(0.02)
        self.buf = b""

    def send(self, line):
        import win32file

        win32file.WriteFile(self.h, (line + "\n").encode("utf-8"))

    def read_line(self, timeout=60.0):
        """The next line, or None at end of pipe; fails after `timeout` (a test must never hang)."""
        import pywintypes
        import win32file
        import win32pipe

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


class Session:
    """One MCP session over a world's pipe, as the relay holds it."""

    def __init__(self, pipe_name):
        self.pipe = PipeClient(pipe_name)
        self.last_id = 0

    def request(self, method, params=None):
        """The answer (result or error) to one request; other lines (notifications) are skipped."""
        self.last_id += 1
        rid = self.last_id
        self.pipe.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}))
        while True:
            line = self.pipe.read_line()
            assert line is not None, "the server closed the session"
            msg = json.loads(line)
            if msg.get("id") == rid and ("result" in msg or "error" in msg):
                return msg

    def initialize(self):
        msg = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "test", "version": "0"}})
        if "result" in msg:
            self.pipe.send(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        return msg

    def rpc(self, method, params=None):
        msg = self.request(method, params)
        assert "result" in msg, msg
        return msg["result"]

    def call(self, tool, args):
        """(is_error, text) of one tools/call."""
        res = self.rpc("tools/call", {"name": tool, "arguments": args})
        return bool(res.get("isError")), "\n".join(c.get("text", "") for c in res["content"])

    def close(self):
        self.pipe.close()


class Central:
    """The running server: sessions on its pipes, its whoami pipe, its admin listener, its worlds."""

    def __init__(self, prefix, worlds, admin_port):
        self.prefix, self.worlds, self.admin_port = prefix, worlds, admin_port
        self._lock = threading.Lock()
        self._pending = []
        self.identified = 0   # identify calls: connections accepted and identified again

    def identify(self, handle):
        """The server's identify: the next caller asked for (None: no caller; REFUSE: refused)."""
        with self._lock:
            self.identified += 1
            caller = self._pending.pop(0) if self._pending else REFUSE
        if caller == REFUSE:
            raise Refused("test refusal")
        return caller

    def _expect(self, caller):
        with self._lock:
            self._pending.append(CALLERS.get(caller, caller) if isinstance(caller, str) else caller)

    @contextmanager
    def session(self, world, caller="sales"):
        """An initialized session on <prefix><world> whose connection is `caller`'s."""
        self._expect(caller)
        s = Session(self.prefix + world)
        try:
            init = s.initialize()
            assert "result" in init, init
            yield s
        finally:
            s.close()

    def call(self, world, tool, args, caller=None):
        """(is_error, text) of one tools/call on a new session of `caller` (None: no caller)."""
        with self.session(world, caller) as s:
            return s.call(tool, args)

    def whoami(self, caller="sales"):
        self._expect(caller)
        p = PipeClient(self.prefix + "whoami")
        try:
            p.send("{}")
            answer = json.loads(p.read_line())
            assert p.read_line() is None     # one line, then the server closes
        finally:
            p.close()
        return answer

    def admin(self, world, action, headers=None):
        import httpx

        return httpx.post(f"http://127.0.0.1:{self.admin_port}/_admin/{world}/{action}",
                          headers=headers if headers is not None else {"X-DMX-Admin": "1"}, timeout=60)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def with_admin_port(config_path: Path) -> int:
    """A free admin port in the config's [central] table, unless it names one."""
    text = config_path.read_text(encoding="utf-8")
    m = re.search(r"^admin_port = (\d+)$", text, re.M)
    if m:
        return int(m.group(1))
    port = free_port()
    config_path.write_text(text.replace("[central]\n", f"[central]\nadmin_port = {port}\n", 1), encoding="utf-8")
    return port


@contextmanager
def serving(config_path, worlds=None, monkeypatch=None, **kw):
    """central.serve in a background portal on dmx-test-<uuid>- pipes; stopped (and checked to leave no
    thread behind) on exit."""
    before = set(threading.enumerate())
    port = with_admin_port(Path(config_path))
    built = {}
    real = central.build_worlds

    def recording(*a, **k):
        served, servers, first = real(*a, **k)
        built.update(served)
        return served, servers, first

    monkeypatch.setattr(central, "build_worlds", recording)
    prefix = f"dmx-test-{uuid.uuid4().hex}-"
    server = Central(prefix, built, port)
    kw.setdefault("identify", server.identify)
    with start_blocking_portal() as portal:
        future, _ = portal.start_task(functools.partial(central.serve, config_path, worlds, pipe_prefix=prefix, **kw))
        try:
            yield server
        finally:
            future.cancel()
    deadline = time.monotonic() + 10
    while (extra := [t for t in threading.enumerate() if t not in before and t.is_alive()]) and \
            time.monotonic() < deadline:
        time.sleep(0.05)
    assert not extra, f"threads left behind: {[t.name for t in extra]}"


@pytest.fixture
def central_pipes(two_worlds, monkeypatch):
    """start(worlds=None) -> Central: the central server of two_worlds, stopped after the test."""
    with ExitStack() as stack:
        yield lambda worlds=None: stack.enter_context(serving(two_worlds, worlds, monkeypatch))


def call(server, world, tool, args, caller=None):
    """(is_error, text) of one tools/call (the relay-actions tests use it too)."""
    return server.call(world, tool, args, caller)


def _sees(text):
    return {n for n in ("Offre A", "Plan B", "Paloma brochure") if n in text}


SEARCH = {"query": "prix palette", "mode": "keyword"}


# --- the worlds over pipes ---------------------------------------------------------------------------

def test_each_world_answers_on_its_own_pipe(central_pipes):
    srv = central_pipes()
    with srv.session("projects") as s:
        projects = {t["name"] for t in s.rpc("tools/list")["tools"]}
    with srv.session("marketing") as s:
        marketing = {t["name"] for t in s.rpc("tools/list")["tools"]}
    assert {"search", "list_projects", "project_card", "catalog", "index_status"} <= projects
    assert "search" in marketing and "list_projects" not in marketing


def test_a_search_is_answered_with_the_injected_caller(central_pipes):
    srv = central_pipes()
    err, sales = srv.call("projects", "search", SEARCH, "sales")
    assert not err and _sees(sales) == {"Offre A"}
    err, eng = srv.call("projects", "search", SEARCH, "eng")
    assert not err and _sees(eng) == {"Plan B"}
    err, brochure = srv.call("marketing", "search", {"query": "palette", "mode": "keyword"}, "eng")
    assert not err and _sees(brochure) == {"Paloma brochure"}


def test_two_sessions_with_different_callers_get_their_own_results(central_pipes):
    srv = central_pipes()
    with srv.session("projects", "sales") as sales, srv.session("projects", "eng") as eng:
        results = [(sales.call("search", SEARCH)), (eng.call("search", SEARCH)), (sales.call("search", SEARCH))]
        both = []
        threads = [threading.Thread(target=lambda s=s: both.append((s, s.call("search", SEARCH))))
                   for s in (sales, eng)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    assert [_sees(text) for _, text in results] == [{"Offre A"}, {"Plan B"}, {"Offre A"}]
    assert not any(err for err, _ in results)
    seen = {("sales" if s is sales else "eng"): _sees(text) for s, (_, text) in both}
    assert seen == {"sales": {"Offre A"}, "eng": {"Plan B"}}


def test_no_caller_is_refused(central_pipes):
    srv = central_pipes()
    err, text = srv.call("projects", "search", {"query": "prix", "mode": "keyword"})   # identify gave no Caller
    assert err and "Not signed in." in text and "Offre" not in text
    srv._expect(REFUSE)                                                                 # identify refused
    s = Session(srv.prefix + "projects")
    try:
        msg = s.initialize()
        assert msg["error"]["message"] == pipes.REFUSED and msg["id"] == 1
        assert s.pipe.read_line() is None
    finally:
        s.close()


class Clock:
    """The connections' clock (pipes._now), moved by hand."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(pipes, "_now", c)
    return c


def test_the_caller_is_refreshed_after_caller_cache_seconds(central_pipes, clock):
    srv = central_pipes()                                   # caller_cache_seconds: the default 300
    with srv.session("projects", "sales") as s:
        err, text = s.call("search", SEARCH)
        assert not err and _sees(text) == {"Offre A"}
        srv._expect("eng")                                  # the same Windows connection, now ENG's
        clock.t += 300
        err, text = s.call("search", SEARCH)
        assert not err and _sees(text) == {"Plan B"}
        err, text = s.call("search", SEARCH)                # the new caller stays for later calls
        assert not err and _sees(text) == {"Plan B"}
    assert srv.identified == 2


def test_a_refused_refresh_fails_the_call_and_closes_the_connection(central_pipes, clock, caplog):
    caplog.set_level(logging.INFO)
    srv = central_pipes()
    with srv.session("projects", "sales") as s:
        assert not s.call("search", SEARCH)[0]
        srv._expect(REFUSE)                                 # the account was disabled
        clock.t += 301
        err, text = s.call("search", SEARCH)
        assert err and text.endswith(pipes.REFUSED) and "Offre" not in text
        assert s.pipe.read_line(timeout=10) is None         # then end of pipe
    lines = [r.getMessage() for r in caplog.records if r.name == "dmx_docs.central" and " search " in r.getMessage()]
    assert lines[-1].startswith("projects search DMX\\sales ") and lines[-1].endswith(" refused")
    assert any("at its new sign-in" in r.getMessage() for r in caplog.records if r.name == "dmx_docs.pipes")


def _cancel(request_id):
    return json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                       "params": {"requestId": request_id, "reason": "test"}})


def _search_call(request_id):
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                       "params": {"name": "search", "arguments": SEARCH}})


def test_a_refused_call_cancelled_during_the_sign_in_closes_the_connection_at_once(two_worlds, monkeypatch, clock):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def identify(handle):
        calls.append(handle)
        if len(calls) == 1:
            return SALES_CALLER
        entered.set()                                       # the new sign-in of the tool call below
        assert release.wait(10)
        raise Refused("test refusal")

    with serving(two_worlds, None, monkeypatch, identify=identify) as srv:
        s = Session(srv.prefix + "projects")
        try:
            assert "result" in s.initialize()
            clock.t += 301
            s.pipe.send(_search_call(41))
            assert entered.wait(10)
            s.pipe.send(_cancel(41))                         # MCP will never answer request 41
            time.sleep(0.5)                                 # the session has the cancel before the refusal
            started = time.monotonic()
            release.set()
            assert s.pipe.read_line(timeout=central.REFUSED_CLOSE_SECONDS + 10) is None   # no answer, end of pipe
            assert time.monotonic() - started < central.REFUSED_CLOSE_SECONDS / 2
        finally:
            release.set()
            s.close()
    assert len(calls) == 2


def test_a_refused_call_cancelled_before_its_answer_closes_the_connection_at_once(central_pipes, clock,
                                                                                   monkeypatch):
    import anyio

    refused, cancel_sent = threading.Event(), threading.Event()
    real = central.refresh_caller

    async def slow_answer(ctx):
        ok = await real(ctx)
        if not ok:                                          # refused: the answer waits for the client's cancel
            refused.set()
            while not cancel_sent.is_set():
                await anyio.sleep(0.01)
            await anyio.sleep(5)                            # interrupted by the cancel: never answered
        return ok

    monkeypatch.setattr(central, "refresh_caller", slow_answer)
    srv = central_pipes()
    with srv.session("projects", "sales") as s:
        srv._expect(REFUSE)
        clock.t += 301
        s.pipe.send(_search_call(42))
        assert refused.wait(30)
        s.pipe.send(_cancel(42))
        cancel_sent.set()
        started = time.monotonic()
        assert s.pipe.read_line(timeout=central.REFUSED_CLOSE_SECONDS + 10) is None
        assert time.monotonic() - started < central.REFUSED_CLOSE_SECONDS / 2


def test_no_refresh_within_caller_cache_seconds(central_pipes, clock):
    srv = central_pipes()
    with srv.session("projects", "sales") as s:
        assert not s.call("search", SEARCH)[0]
        clock.t += 299
        err, text = s.call("search", SEARCH)
        assert not err and _sees(text) == {"Offre A"}
    assert srv.identified == 1


def test_idle_sessions_do_not_block_a_tool_call(central_pipes):
    srv = central_pipes()
    with ExitStack() as stack:
        for _ in range(45):
            stack.enter_context(srv.session("projects", "sales"))
        started = time.monotonic()
        with srv.session("projects", "eng") as s:
            err, text = s.call("index_status", {})
        assert not err and time.monotonic() - started < 10


def test_whoami_pipe_reports_the_caller(central_pipes):
    srv = central_pipes()
    assert srv.whoami("sales") == {"caller": "DMX\\sales", "admin": False, "groups": len(SALES_CALLER.sids),
                                   "not_served": {}}


def test_a_world_without_acl_is_refused_at_start(tmp_path):
    path = write_config(tmp_path, projects_access="world")
    with pytest.raises(ValueError, match="projects"):
        central.build_worlds(path)


def test_busy_when_all_workers_are_taken(two_worlds, central_pipes, monkeypatch):
    write_config(two_worlds.parent, "workers = 1\nbusy_seconds = 0.2")
    entered, release = threading.Event(), threading.Event()
    real_search = DocTools.search

    def blocked_search(self, *a, **k):
        entered.set()
        assert release.wait(10)
        return real_search(self, *a, **k)

    monkeypatch.setattr(DocTools, "search", blocked_search)
    srv = central_pipes()
    with srv.session("projects", "sales") as s:
        first: list = []
        t = threading.Thread(target=lambda: first.append(s.call("search", {"query": "prix", "mode": "keyword"})))
        t.start()
        try:
            assert entered.wait(10)
            # the event loop is free while the worker runs the blocked call
            assert srv.whoami("eng")["caller"] == "DMX\\eng"
            started = time.monotonic()
            err, text = srv.call("marketing", "list_folder", {}, "eng")   # another world, the same pool
            waited = time.monotonic() - started
        finally:
            release.set()
            t.join(10)
    assert err and "The server is busy, try again in a minute." in text
    assert 0.2 <= waited < 5
    assert first and not first[0][0] and _sees(first[0][1]) == {"Offre A"}
    err, text = srv.call("marketing", "list_folder", {}, "eng")     # the worker is free again
    assert not err


def test_log_line_has_world_tool_caller_and_no_arguments(central_pipes, caplog):
    caplog.set_level(logging.INFO, logger="dmx_docs.central")
    srv = central_pipes()
    srv.call("projects", "search", {"query": "secretword prix", "mode": "keyword"}, "sales")
    srv.call("marketing", "search", {"query": "secretword", "mode": "keyword"}, "eng")
    lines = [r.getMessage() for r in caplog.records if r.name == "dmx_docs.central" and " search " in r.getMessage()]
    assert len(lines) == 2
    assert lines[0].startswith("projects search DMX\\sales ") and re.search(r"\d+\.\d+ s ok$", lines[0])
    assert lines[1].startswith("marketing search DMX\\eng ")   # the tool's name, not marketing_search
    assert not any("secretword" in r.getMessage() or "keyword" in r.getMessage() for r in caplog.records)


def test_a_failing_call_logs_no_argument_and_answers_as_in_local_mode(two_worlds, central_pipes, caplog):
    from mcp import Client

    from dmx_docs.server import build_server

    caplog.set_level(logging.DEBUG)   # every logger, the MCP library's too
    args = {"path": "C:\\secretword\\offre.pdf"}   # outside the indexed folders: the tool raises
    srv = central_pipes()
    err, text = srv.call("projects", "read_document", args, "sales")
    assert err
    for record in caplog.records:
        assert "secretword" not in record.getMessage(), record.name
        assert not record.exc_info or "secretword" not in logging.Formatter().formatException(record.exc_info)
        assert "secretword" not in (record.exc_text or "")
    lines = [r.getMessage() for r in caplog.records if r.name == "dmx_docs.central"
             and "read_document" in r.getMessage()]
    assert len(lines) == 1 and re.match(r"projects read_document DMX\\sales \d+\.\d+ s error \w+$", lines[0])

    async def local():
        cfg = load_config(two_worlds, world="projects")
        async with Client(build_server(cfg, SALES_CALLER)) as c:
            return await c.call_tool("read_document", args)

    assert text == asyncio.run(local()).content[0].text   # the answer is the local server's


def test_a_line_that_is_not_a_message_is_not_logged_and_the_session_goes_on(central_pipes, caplog):
    caplog.set_level(logging.DEBUG)
    srv = central_pipes()
    with srv.session("projects", "sales") as s:
        s.pipe.send('{"secretword": [')
        s.pipe.send('{"jsonrpc": "2.0", "method": "notifications/other", "params": {"q": "secretword"}}')
        assert "search" in {t["name"] for t in s.rpc("tools/list")["tools"]}
    assert not any("secretword" in r.getMessage() for r in caplog.records)


def test_tool_schemas_are_unchanged_in_central_mode(tmp_path):
    from mcp import Client

    from dmx_docs.server import build_server

    async def listed(server):
        async with Client(server) as client:
            return [t.model_dump() for t in (await client.list_tools()).tools]

    for profile in ("projects", "marketing", "documentation", "offers", "engineering", "service", "none"):
        cfg = Config(roots=[str(tmp_path)], data_dir=tmp_path / "data", world=profile, world_title=profile,
                     profile=profile, embedding_model="hash:256", access="acl")
        local = asyncio.run(listed(build_server(cfg, Caller(frozenset()))))
        remote = asyncio.run(listed(build_server(cfg, central=True)))
        assert local == remote, profile
        assert all("ctx" not in json.dumps(t["input_schema"] if "input_schema" in t else t["inputSchema"])
                   for t in remote)


def test_a_central_call_without_a_connection_is_not_signed_in(two_worlds):
    from mcp import Client

    from dmx_docs.server import build_server

    async def run():
        async with Client(build_server(load_config(two_worlds, world="projects"), central=True)) as client:
            return await client.call_tool("search", {"query": "prix", "mode": "keyword"})

    res = asyncio.run(run())
    assert res.is_error if hasattr(res, "is_error") else res.isError
    assert "Not signed in." in res.content[0].text


def test_the_central_fixed_caller_reads_nothing(two_worlds):
    world = central.World(load_config(two_worlds, world="projects"))
    assert world.tools.access.caller.sids == frozenset() and not world.tools.access.caller.admin
    assert _sees(world.tools.search("prix palette", mode="keyword")) == set()


def test_access_is_taken_from_the_pool_once_per_call(central_pipes, monkeypatch):
    calls = []
    real = AccessPool.for_caller
    monkeypatch.setattr(AccessPool, "for_caller", lambda self, c: calls.append(c.label) or real(self, c))
    srv = central_pipes()
    srv.call("projects", "search", SEARCH, "sales")
    srv.call("projects", "list_projects", {}, "eng")
    assert calls == ["DMX\\sales", "DMX\\eng"]


def test_central_settings_reach_the_pools_and_the_sign_in(two_worlds, monkeypatch):
    write_config(two_worlds.parent, "workers = 2\nbusy_seconds = 7\ncaller_cache_seconds = 42\n"
                                    "max_connections = 3\nfirst_line_seconds = 5")
    cfg = load_config(two_worlds, world="projects")
    assert (cfg.central_workers, cfg.central_busy_seconds, cfg.central_caller_cache_seconds,
            cfg.central_max_connections, cfg.central_first_line_seconds) == (2, 7, 42, 3, 5)
    assert central.World(cfg).tools._pool.cache_seconds == 42
    made, served = [], []
    monkeypatch.setattr(central, "allowed_domain", lambda configured: "S-1-5-21-9-9-9")
    monkeypatch.setattr(pipes, "token_identify",
                        lambda admins, domain, cache: made.append((admins, domain, cache.seconds)) or (lambda h: None))
    real_serve_pipe = central.serve_pipe

    async def recording(name, handler, identify, **kw):
        served.append((name, kw["max_connections"], kw["first_line_seconds"]))
        await real_serve_pipe(name, handler, identify, **kw)

    monkeypatch.setattr(central, "serve_pipe", recording)
    with serving(two_worlds, monkeypatch=monkeypatch, identify=None) as srv:
        pass
    assert made == [([], "S-1-5-21-9-9-9", 42)]
    assert sorted(served) == sorted((srv.prefix + n, 3, 5) for n in ("projects", "marketing", "whoami"))


def test_central_defaults(tmp_path):
    cfg = load_config(write_config(tmp_path), world="projects")
    assert (cfg.central_admin_port, cfg.central_workers, cfg.central_busy_seconds, cfg.central_caller_cache_seconds,
            cfg.central_max_connections, cfg.central_first_line_seconds) == (8766, 4, 30, 300, 50, 30)
    assert not any(hasattr(cfg, f"central_{k}") for k in ("port", "certfile", "keyfile"))


def test_old_http_keys_are_ignored_with_a_warning(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    path = write_config(tmp_path, "port = 9443\ncertfile = 'vm.crt'\nworkers = 3")
    cfg = load_config(path, world="projects")
    assert cfg.central_workers == 3
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "port" in warnings[0] and "certfile" in warnings[0], warnings
    assert "keyfile" not in warnings[0]


def test_a_world_without_enough_memory_is_not_served(central_pipes, monkeypatch):
    gb = 1024 ** 3
    monkeypatch.setattr(central, "free_memory_bytes", lambda: 2 * gb)
    monkeypatch.setattr(central, "vector_file_bytes", lambda cfg: 5 * gb if cfg.world == "marketing" else 0)
    srv = central_pipes()
    assert srv.whoami("sales")["not_served"] == {"marketing": "not enough memory"}
    err, status = srv.call("projects", "index_status", {}, "sales")
    assert not err and "marketing: not served: not enough memory" in status
    err, text = srv.call("marketing", "search", {"query": "palette", "mode": "keyword"}, "sales")
    assert err and "marketing: not served: not enough memory" in text and "Paloma" not in text
    err, text = srv.call("projects", "search", {"query": "prix", "mode": "keyword"}, "sales")
    assert not err and _sees(text) == {"Offre A"}


def test_vector_file_bytes_counts_the_current_vector_files(two_worlds):
    cfg = load_config(two_worlds, world="projects")
    world = central.World(cfg)
    con = world.tools._con()
    try:
        world.tools.searcher.vectors.ensure(con)   # writes this version's cache files
    finally:
        con.close()
    files = list(cfg.world_dir.glob("vec_*.npy"))
    assert files and central.vector_file_bytes(cfg) == sum(f.stat().st_size for f in files)


def _world_with_vectors(two_worlds):
    cfg = load_config(two_worlds, world="projects")
    world = central.World(cfg)
    world.load_vectors()   # writes this version's .npy caches
    return cfg, world


def test_the_cache_warmer_reads_the_database_and_the_vector_caches(two_worlds):
    cfg, world = _world_with_vectors(two_worlds)
    files = central.warm_files(cfg)
    assert files[0] == cfg.db_path or files[0].suffix == ".npy"
    assert cfg.db_path in files and any(p.name.startswith("vec_") for p in files)
    assert not any(p.suffix == ".faiss" or "prev" in p.name for p in files)
    sizes = [p.stat().st_size for p in files]
    assert sizes == sorted(sizes, reverse=True)
    warmer = central.CacheWarmer(free_memory=lambda: None)
    assert warmer.warm(world) == sum(sizes) and not world.warming


def test_the_cache_warmer_skips_a_file_bigger_than_the_free_memory(two_worlds):
    cfg, world = _world_with_vectors(two_worlds)
    small = min(p.stat().st_size for p in central.warm_files(cfg))
    warmer = central.CacheWarmer(free_memory=lambda: central.WARM_MARGIN_BYTES + small)
    assert warmer.warm(world) == sum(s for s in (p.stat().st_size for p in central.warm_files(cfg)) if s <= small)


def test_the_cache_warmer_leaves_a_paused_world(two_worlds, monkeypatch):
    cfg, world = _world_with_vectors(two_worlds)
    monkeypatch.setattr(central, "WARM_BLOCK_BYTES", 1024)
    reads = []
    real_open = open

    def counting_open(path, *a, **kw):
        f = real_open(path, *a, **kw)
        real_read = f.read

        def read(n):
            reads.append(n)
            if len(reads) == 2:
                world.paused = True   # the update pauses the world while its files are read
            return real_read(n)

        return type("F", (), {"read": staticmethod(read), "__enter__": lambda s: s,
                              "__exit__": lambda s, *e: f.close()})()

    monkeypatch.setattr("builtins.open", counting_open)
    warmer = central.CacheWarmer(free_memory=lambda: None)
    assert warmer.warm(world) == 2 * 1024 and len(reads) == 2 and not world.warming
    reads.clear()
    assert warmer.warm(world) == 0 and reads == []   # still paused: nothing is opened


def test_serve_all_reads_every_world_before_opening_it_and_again_after_an_update(central_pipes, monkeypatch):
    order, warmed = [], []
    real_read, real_refresh = central.read_into_cache, central.sources.refresh
    monkeypatch.setattr(central, "read_into_cache", lambda name, cfg, *a, **k: order.append(("read", name))
                        or real_read(name, cfg, *a, **k))
    monkeypatch.setattr(central.sources, "refresh", lambda cfg: order.append(("open", cfg.world)) or real_refresh(cfg))
    srv = central_pipes()
    for name in ("projects", "marketing"):
        assert order.index(("read", name)) < order.index(("open", name)), order
    assert order.index(("open", "projects")) < order.index(("read", "marketing")), order
    monkeypatch.setattr(central.CacheWarmer, "warm", lambda self, world: warmed.append(world.name) or 0)
    srv.admin("projects", "pause")
    srv.admin("projects", "resume")
    deadline = time.monotonic() + 10
    while not warmed and time.monotonic() < deadline:
        time.sleep(0.02)
    assert warmed == ["projects"]


def test_warm_cache_can_be_turned_off(two_worlds, monkeypatch):
    write_config(two_worlds.parent, "warm_cache = false")
    assert load_config(two_worlds, world="projects").central_warm_cache is False
    monkeypatch.setattr(central.CacheWarmer, "add", lambda self, world: pytest.fail("warmed"))
    monkeypatch.setattr(central, "read_into_cache", lambda *a, **k: pytest.fail("read"))
    with serving(two_worlds, monkeypatch=monkeypatch) as srv:
        assert srv.worlds["projects"].warmer is None


def test_only_the_chosen_worlds_are_served(central_pipes):
    import pywintypes

    srv = central_pipes(["marketing"])
    with pytest.raises(pywintypes.error) as e:
        PipeClient(srv.prefix + "projects", wait=0.3)
    assert e.value.winerror == 2
    assert not srv.call("marketing", "list_folder", {}, "sales")[0]
    assert set(srv.worlds) == {"marketing"}


def test_cli_serve_all_runs_the_pipe_server(two_worlds, monkeypatch):
    runs = []

    async def fake_serve(config_path, worlds=None, **kw):
        runs.append((Path(config_path), worlds, kw))

    monkeypatch.setattr(central, "serve", fake_serve)
    cli.main(["--config", str(two_worlds), "serve-all", "--worlds", "projects"])
    cli.main(["--config", str(two_worlds), "serve-all"])
    assert runs == [(two_worlds, ["projects"], {}), (two_worlds, None, {})]


def test_cli_serve_all_has_no_host_or_port(two_worlds, monkeypatch, capsys):
    async def fake_serve(*a, **k):
        raise AssertionError("must not start")

    monkeypatch.setattr(central, "serve", fake_serve)
    for option in (["--port", "1"], ["--host", "0.0.0.0"]):
        with pytest.raises(SystemExit) as e:
            cli.main(["--config", str(two_worlds), "serve-all", *option])
        assert e.value.code == 2
    assert "named pipe" in cli_help("serve-all")


def cli_help(command):
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        cli.main(["--help"])
    return " ".join(out.getvalue().split())


# --- pause and resume of one world (its nightly update) ---------------------------------------------

LOOPBACK = ("127.0.0.1", 50000)
UPDATING = "This world is being updated, try again in a few minutes."


def _blocked_search(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    real_search = DocTools.search

    def blocked_search(self, *a, **k):
        entered.set()
        assert release.wait(10)
        return real_search(self, *a, **k)

    monkeypatch.setattr(DocTools, "search", blocked_search)
    return entered, release


def test_pause_lets_the_running_call_finish_then_refuses_new_ones(central_pipes, monkeypatch):
    entered, release = _blocked_search(monkeypatch)
    srv = central_pipes()
    with srv.session("projects", "sales") as s:
        first: list = []
        t = threading.Thread(target=lambda: first.append(s.call("search", {"query": "prix", "mode": "keyword"})))
        t.start()
        answer: list = []
        pauser = None
        try:
            assert entered.wait(10)
            pauser = threading.Thread(target=lambda: answer.append(srv.admin("projects", "pause")))
            pauser.start()
            deadline = time.monotonic() + 10
            while not srv.worlds["projects"].paused and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.5)
            assert not answer, "pause answered while a call was still running"
            # new calls are refused already: the world is closing
            err, text = srv.call("projects", "list_folder", {}, "sales")
            assert err and UPDATING in text
        finally:
            release.set()
            t.join(10)
            if pauser:
                pauser.join(10)
    assert first and not first[0][0] and _sees(first[0][1]) == {"Offre A"}   # the running call finished
    assert answer[0].status_code == 200 and answer[0].json() == {"paused": True, "running": 0}


def test_pause_really_releases_the_vector_files(central_pipes):
    srv = central_pipes()
    world = srv.worlds["projects"]
    vectors = world.tools.searcher.vectors
    assert vectors.ids is not None
    assert srv.admin("projects", "pause").json()["paused"] is True
    assert vectors.ids is None and vectors.mat is None and vectors.ivf is None
    # Windows: a memory-mapped file cannot be deleted or replaced
    for p in list(world.cfg.world_dir.glob("vec_*")):
        p.unlink()


def test_pause_gives_up_waiting_after_the_limit(central_pipes, monkeypatch):
    monkeypatch.setattr(central, "PAUSE_WAIT_SECONDS", 0.3)
    entered, release = _blocked_search(monkeypatch)
    srv = central_pipes()
    with srv.session("projects", "sales") as s:
        t = threading.Thread(target=lambda: s.call("search", {"query": "prix", "mode": "keyword"}))
        t.start()
        try:
            assert entered.wait(10)
            r = srv.admin("projects", "pause")
        finally:
            release.set()
            t.join(10)
    assert r.json() == {"paused": True, "running": 1}


def test_other_worlds_answer_while_one_is_paused(central_pipes):
    srv = central_pipes()
    assert srv.admin("projects", "pause").status_code == 200
    err, text = srv.call("projects", "search", {"query": "prix", "mode": "keyword"}, "sales")
    assert err and UPDATING in text and "Offre" not in text
    err, text = srv.call("marketing", "search", {"query": "palette", "mode": "keyword"}, "eng")
    assert not err and _sees(text) == {"Paloma brochure"}


def test_resume_reloads_the_world(central_pipes):
    srv = central_pipes()
    world = srv.worlds["projects"]
    assert srv.admin("projects", "pause").status_code == 200
    assert world.tools.searcher.vectors.ids is None
    r = srv.admin("projects", "resume")
    assert r.status_code == 200 and r.json() == {"paused": False}
    assert world.tools.searcher.vectors.ids is not None          # reloaded at once, not at the first search
    err, text = srv.call("projects", "search", {"query": "prix palette"}, "sales")
    assert not err and _sees(text) == {"Offre A"}


def test_resume_picks_up_new_files(central_pipes):
    srv = central_pipes()
    world = srv.worlds["projects"]
    old = world.tools.searcher.vectors.version
    srv.admin("projects", "pause")
    con = __import__("sqlite3").connect(world.cfg.db_path)
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('vec_version', 'newversion')")
    con.commit()
    con.close()
    srv.admin("projects", "resume")
    assert world.tools.searcher.vectors.version == "newversion" != old


def test_admin_from_another_address_is_refused(central_pipes):
    from starlette.testclient import TestClient

    srv = central_pipes()

    def admin_client(peer):
        return TestClient(central.build_admin_app(srv.worlds), client=peer, headers={"X-DMX-Admin": "1"})

    with admin_client(("10.0.0.5", 50000)) as client:
        assert client.post("/_admin/projects/pause").status_code == 403
        assert client.post("/_admin/projects/resume").status_code == 403
    err, text = srv.call("projects", "search", {"query": "prix", "mode": "keyword"}, "sales")
    assert not err   # the refused pause changed nothing
    with admin_client(("::1", 50000)) as client:
        assert client.post("/_admin/projects/pause").status_code == 200
    with admin_client(("::ffff:127.0.0.1", 50000)) as client:   # IPv4-mapped loopback
        assert client.post("/_admin/projects/pause").status_code == 200
    with admin_client(("::ffff:10.0.0.5", 50000)) as client:
        assert client.post("/_admin/projects/pause").status_code == 403


def test_admin_needs_the_custom_header_and_refuses_a_browser_origin(central_pipes):
    srv = central_pipes()
    for headers in ({"X-DMX-Admin": "0"}, {"X-DMX-Admin": "1", "Origin": "http://evil.example"},
                    {"X-DMX-Admin": ""}, {}):
        for action in ("pause", "resume"):
            assert srv.admin("projects", action, headers=headers).status_code == 403, headers
    assert not srv.call("projects", "search", {"query": "prix", "mode": "keyword"}, "sales")[0]  # still open


def test_a_world_paused_too_long_reopens_by_itself(central_pipes, monkeypatch, caplog):
    monkeypatch.setattr(central, "MAX_PAUSE_SECONDS", 0.3)
    caplog.set_level(logging.WARNING)
    srv = central_pipes()
    srv.admin("projects", "pause")
    err, text = srv.call("projects", "search", {"query": "prix", "mode": "keyword"}, "sales")
    assert err and UPDATING in text
    time.sleep(0.4)
    err, text = srv.call("projects", "search", {"query": "prix", "mode": "keyword"}, "sales")
    assert not err and _sees(text) == {"Offre A"}
    assert "reopened by itself" in caplog.text


def test_the_admin_listener_runs_in_the_server_on_loopback_only(two_worlds, monkeypatch):
    import httpx

    with serving(two_worlds, monkeypatch=monkeypatch) as srv:
        assert srv.admin("projects", "pause", headers={}).status_code == 403           # no header
        r = srv.admin("projects", "pause")
        assert r.status_code == 200 and r.json() == {"paused": True, "running": 0}
        assert srv.worlds["projects"].paused
        r = srv.admin("projects", "resume")
        assert r.json() == {"paused": False} and not srv.worlds["projects"].paused
    with pytest.raises(httpx.HTTPError):
        srv.admin("projects", "pause")      # stopped with the server


def test_the_server_does_not_start_when_the_admin_port_is_taken(two_worlds, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        write_config(two_worlds.parent, f"admin_port = {s.getsockname()[1]}")
        with pytest.raises(BaseException) as e:
            with serving(two_worlds, monkeypatch=monkeypatch):
                pass
    assert "admin listener" in repr(e.value) or any("admin listener" in str(x) for x in getattr(e.value, "exceptions", []))


def test_a_second_server_on_the_same_pipes_does_not_start(two_worlds, monkeypatch):
    with serving(two_worlds, monkeypatch=monkeypatch) as srv:
        text = two_worlds.read_text(encoding="utf-8")            # another admin port: only the pipes clash
        two_worlds.write_text(re.sub(r"admin_port = \d+", f"admin_port = {free_port()}", text), encoding="utf-8")
        with start_blocking_portal() as portal:
            with pytest.raises(RuntimeError, match="already served"):
                portal.call(functools.partial(central.serve, two_worlds, pipe_prefix=srv.prefix,
                                              identify=srv.identify))
        assert srv.whoami("sales")["caller"] == "DMX\\sales"      # the first one still answers


def test_admin_unknown_world_is_404(central_pipes):
    srv = central_pipes()
    assert srv.admin("nothing", "pause").status_code == 404
