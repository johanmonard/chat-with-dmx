"""The relay extension (relay/dmx-relay.ps1): run as a real PowerShell process against a fake central server
(pipes.serve_pipe on a test pipe name, with a scripted handler and a fake identify) for its stdin/stdout
behaviour, and the .mcpb builder."""

import base64
import json
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

import anyio
import pytest
from anyio.from_thread import start_blocking_portal

from dmx_docs import pipes
from dmx_docs.access import Caller

ROOT = Path(__file__).resolve().parents[1]
RELAY = ROOT / "relay" / "dmx-relay.ps1"
WORLD = "projects"
ME = Caller(frozenset({"S-1-5-21-1-2-3-1001"}), label="DMX\\a")
UNREACHABLE = "The dmx server (.) cannot be reached. Check the network or ask IT."
BUSY = "The dmx server is busy (too many connections). Try again in a minute."

pytestmark = pytest.mark.skipif(sys.platform != "win32" or not shutil.which("powershell.exe"),
                                reason="the relay is a Windows PowerShell script")

PREFIX = ""   # this test's pipe prefix (dmx-test-<uuid>-), set by _prefix


@pytest.fixture(autouse=True)
def _prefix():
    global PREFIX
    PREFIX = f"dmx-test-{uuid.uuid4().hex}-"
    yield PREFIX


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


class Fake:
    """A fake central server: received = the lines it read (all connections), in order."""

    def __init__(self, name):
        self.name = name
        self.received = []

    def wait_received(self, n, timeout=10.0):
        deadline = time.monotonic() + timeout
        while len(self.received) < n and time.monotonic() < deadline:
            time.sleep(0.02)
        return self.received


@contextmanager
def serving(handler_for, name, identify=None, **kw):
    """serve_pipe(name, handler_for(fake), identify) in a blocking portal until the block ends."""
    fake = Fake(name)
    done = threading.Event()
    handler = handler_for(fake)

    async def run(*, task_status=anyio.TASK_STATUS_IGNORED):
        try:
            await pipes.serve_pipe(name, handler, identify or (lambda handle: ME), task_status=task_status, **kw)
        finally:
            done.set()

    with start_blocking_portal() as portal:
        future, _ = portal.start_task(run)
        try:
            yield fake
        finally:
            future.cancel()
            assert done.wait(5), "serve_pipe did not return within 5 s"


@pytest.fixture
def fake_server():
    """fake_server(reply_or_handler, world=WORLD, **serve_pipe options) -> Fake, served until the test ends.
    reply(request dict) -> answer dict or None (nothing sent); or handler=async fn(conn, fake)."""
    with ExitStack() as stack:
        def start(reply=None, *, handler=None, world=WORLD, **kw):
            if handler is None:
                handler = answering(reply)
            return stack.enter_context(serving(lambda fake: (lambda conn: handler(conn, fake)), PREFIX + world, **kw))
        yield start


def answering(reply):
    async def handler(conn, fake):
        while (line := await conn.receive_line()) is not None:
            fake.received.append(line)
            out = reply(json.loads(line))
            if out is not None:
                await conn.send_line(json.dumps(out, ensure_ascii=False))
    return handler


def echo(req):
    if "id" not in req:
        return None
    return {"jsonrpc": "2.0", "id": req["id"], "result": {"echo": req}}


def to_bytes(lines):
    return b"".join(json.dumps(m, ensure_ascii=False).encode("utf-8") + b"\n" for m in lines)


def relay_args(*extra, world=WORLD):
    return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(RELAY),
            "-Server", ".", "-World", world, "-PipePrefix", PREFIX, *extra]


def relay_process(lines, *extra, timeout=90):
    """Feed `lines` (dicts) to the relay, close stdin, return the finished process."""
    return subprocess.run(relay_args(*extra), input=to_bytes(lines), capture_output=True, timeout=timeout)


def run_relay(lines, *extra, timeout=90):
    """Feed `lines` (dicts) to the relay, close stdin, return (stdout bytes, stderr bytes)."""
    p = relay_process(lines, *extra, timeout=timeout)
    return p.stdout, p.stderr


def out_lines(stdout: bytes) -> list[dict]:
    assert not stdout.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in stdout
    text = stdout.decode("utf-8")
    return [json.loads(x) for x in text.split("\n") if x]


def test_request_and_response_pass_through_unchanged(fake_server):
    fake = fake_server(echo)
    msg = {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}}
    out, err = run_relay([msg])
    assert out_lines(out) == [{"jsonrpc": "2.0", "id": 7, "result": {"echo": msg}}]
    assert err == b""
    assert fake.received == [json.dumps(msg, ensure_ascii=False)]   # the very line, unchanged


def test_french_text_round_trips(fake_server):
    fake = fake_server(echo)
    text = "pr\u00e9henseur \u00e0 ventouses \u00ab \u00e7 \u00bb"
    msg = {"jsonrpc": "2.0", "id": "a", "method": "tools/call", "params": {"arguments": {"query": text}}}
    out, _ = run_relay([msg])
    assert json.loads(fake.received[0])["params"]["arguments"]["query"] == text
    assert out_lines(out)[0]["result"]["echo"]["params"]["arguments"]["query"] == text
    assert text.encode("utf-8") in out  # real UTF-8 on stdout, not escapes


def test_notification_writes_nothing(fake_server):
    fake = fake_server(echo)
    p = relay_process([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert p.stdout == b"" and p.returncode == 0
    assert len(fake.wait_received(1)) == 1


def test_several_messages_share_one_connection(fake_server):
    connections = []

    async def handler(conn, fake):
        connections.append(conn)
        await answering(echo)(conn, fake)

    fake = fake_server(handler=handler)
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}]
    p = relay_process(msgs)
    assert [r["id"] for r in out_lines(p.stdout)] == [1, 2]
    assert p.returncode == 0
    assert len(fake.received) == 3 and len(connections) == 1


def test_unreachable_server_gives_a_jsonrpc_error_with_the_id():
    p = relay_process([{"jsonrpc": "2.0", "method": "notifications/initialized"},
                       {"jsonrpc": "2.0", "id": 3, "method": "ping"}])
    [r] = out_lines(p.stdout)
    assert r["id"] == 3 and r["error"]["message"] == UNREACHABLE
    assert p.returncode != 0


def test_access_denied_gives_the_account_message():
    import win32api
    import win32con
    import win32file
    import win32pipe
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    me = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    token.Close()
    dacl = win32security.ACL()
    dacl.AddAccessDeniedAce(win32security.ACL_REVISION, pipes.FILE_ALL_ACCESS, me)
    sd = win32security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorDacl(1, dacl, 0)
    sa = win32security.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR = sd
    h = win32pipe.CreateNamedPipe(pipes.PIPE_PREFIX + PREFIX + WORLD,
                                  win32pipe.PIPE_ACCESS_DUPLEX | win32file.FILE_FLAG_OVERLAPPED,
                                  win32pipe.PIPE_TYPE_BYTE, 1, 4096, 4096, 0, sa)
    try:
        p = relay_process([{"jsonrpc": "2.0", "id": "k", "method": "initialize"}])
    finally:
        h.Close()
    [r] = out_lines(p.stdout)
    assert r["id"] == "k" and r["error"]["message"] == pipes.REFUSED
    assert p.returncode != 0


def test_busy_gives_the_busy_message(fake_server):
    import win32file

    fake_server(echo, max_connections=1)
    holder = win32file.CreateFile(pipes.PIPE_PREFIX + PREFIX + WORLD,
                                  win32file.GENERIC_READ | win32file.GENERIC_WRITE, 0, None,
                                  win32file.OPEN_EXISTING, 0, None)
    try:
        win32file.WriteFile(holder, b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        time.sleep(0.5)   # the server takes the connection (its only one)
        p = relay_process([{"jsonrpc": "2.0", "id": 4, "method": "ping"}])
    finally:
        holder.Close()
    [r] = out_lines(p.stdout)
    assert r["id"] == 4 and r["error"]["message"] == BUSY
    assert p.returncode != 0


def test_server_messages_without_a_request_pass_through(fake_server):
    note = {"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "\u00e9t\u00e9"}}

    async def handler(conn, fake):
        line = await conn.receive_line()
        fake.received.append(line)
        await conn.send_line(json.dumps(note, ensure_ascii=False))
        await conn.send_line(json.dumps(echo(json.loads(line)), ensure_ascii=False))
        while await conn.receive_line() is not None:
            pass

    fake_server(handler=handler)
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    out, _ = run_relay([msg])
    assert out_lines(out) == [note, echo(msg)]


def test_replies_can_come_out_of_order(fake_server, tmp_path):
    wrong = marker(save_payload(file="Wrong.png"))
    right = marker(save_payload(file="Right.png", data=b"right"))

    async def handler(conn, fake):
        first = json.loads(await conn.receive_line())
        second = json.loads(await conn.receive_line())
        await conn.send_line(json.dumps(text_result(second["id"], wrong)))
        await conn.send_line(json.dumps(text_result(first["id"], right)))
        while await conn.receive_line() is not None:
            pass

    fake_server(handler=handler)
    exports = tmp_path / "exp"
    out, _ = run_relay([tool_call("export_image", 1), tool_call("search", 2)], "-ExportDir", str(exports))
    first, second = out_lines(out)
    assert first["id"] == 2 and first["result"]["content"][0]["text"] == wrong   # not its marker: plain text
    assert second["id"] == 1 and second["result"]["content"][0]["text"].startswith("Saved ")
    assert sorted(x.name for x in exports.iterdir()) == ["Right.png"]
    assert (exports / "Right.png").read_bytes() == b"right"


def test_the_pipe_breaking_errors_pending_requests_and_exits(fake_server):
    async def handler(conn, fake):
        fake.received.append(await conn.receive_line())   # then the connection closes

    fake = fake_server(handler=handler)
    p = subprocess.Popen(relay_args(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        p.stdin.write(to_bytes([{"jsonrpc": "2.0", "id": 5, "method": "tools/list"}]))
        p.stdin.flush()   # stdin stays open: the relay must notice the pipe itself
        assert fake.wait_received(1, timeout=30)
        code = p.wait(timeout=10)
        out = p.stdout.read()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        for f in (p.stdin, p.stdout, p.stderr):
            f.close()
    [r] = out_lines(out)
    assert r["id"] == 5 and r["error"]["message"] == UNREACHABLE
    assert code != 0


def cancel(request_id):
    return {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": request_id, "reason": "x"}}


def test_a_cancelled_request_gets_no_error_when_the_pipe_breaks(fake_server):
    async def handler(conn, fake):
        for _ in range(3):
            fake.received.append(await conn.receive_line())   # then the connection closes

    fake = fake_server(handler=handler)
    p = subprocess.Popen(relay_args(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        p.stdin.write(to_bytes([{"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
                                {"jsonrpc": "2.0", "id": "six", "method": "tools/list"},
                                cancel(5)]))
        p.stdin.flush()   # stdin stays open: the relay notices the pipe itself
        assert len(fake.wait_received(3, timeout=30)) == 3
        code = p.wait(timeout=10)
        out = p.stdout.read()
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        for f in (p.stdin, p.stdout, p.stderr):
            f.close()
    [r] = out_lines(out)   # only the request still awaited
    assert r["id"] == "six" and r["error"]["message"] == UNREACHABLE
    assert code != 0


def test_stdin_ending_with_only_cancelled_requests_exits_at_once(fake_server):
    fake = fake_server(lambda req: None)   # never answers
    started = time.monotonic()
    p = relay_process([tool_call("export_image", 1), cancel(1)], timeout=60)
    elapsed = time.monotonic() - started
    assert p.returncode == 0 and p.stdout == b""
    assert elapsed < 15   # not the 30 s the relay waits for answers still awaited
    assert len(fake.wait_received(2)) == 2


def test_the_relay_connects_at_identification_level(fake_server):
    import win32api
    import win32security

    levels = []

    def identify(handle):
        win32security.ImpersonateNamedPipeClient(handle)
        try:
            token = win32security.OpenThreadToken(win32api.GetCurrentThread(), win32security.TOKEN_QUERY, True)
        finally:
            win32security.RevertToSelf()
        try:
            levels.append(win32security.GetTokenInformation(token, win32security.TokenImpersonationLevel))
        finally:
            token.Close()
        return ME

    fake_server(echo, identify=identify)
    out, _ = run_relay([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert out_lines(out)[0]["id"] == 1
    assert levels == [win32security.SecurityIdentification]


@pytest.mark.parametrize("answer,code", [
    ({"caller": "DMX\\j\u00e9r\u00f4me", "admin": False, "groups": 3, "not_served": {}}, 0),
    ({"error": "Not signed in."}, 1),
])
def test_whoami_prints_the_answer(fake_server, answer, code):
    async def handler(conn, fake):
        fake.received.append(await conn.receive_line())
        await conn.send_line(json.dumps(answer, ensure_ascii=False))

    fake = fake_server(handler=handler, world="whoami")
    p = subprocess.run(relay_args("-WhoAmI"), capture_output=True, timeout=60)
    assert json.loads(p.stdout.decode("utf-8")) == answer
    assert p.returncode == code
    assert len(fake.received) == 1


def test_whoami_without_a_server_fails():
    p = subprocess.run(relay_args("-WhoAmI"), capture_output=True, timeout=60)
    assert p.returncode == 1 and p.stdout == b""
    assert UNREACHABLE.encode() in p.stderr


def text_result(id, text, is_error=False):
    return {"jsonrpc": "2.0", "id": id, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}}


def marker_reply(marker_text, is_error=False):
    def reply(req):
        return text_result(req["id"], marker_text, is_error) if "id" in req else None
    return reply


def marker(payload):
    return "DMX-RELAY " + json.dumps(payload, ensure_ascii=True)


def tool_call(name, id=5):
    return {"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {"name": name, "arguments": {}}}


def save_payload(file="Plan_p2.png", data=b"x", what="page 2", source="A/Plan.pdf"):
    return {"action": "save", "file": file, "what": what, "source": source,
            "data": base64.b64encode(data).decode()}


@pytest.fixture
def run_marker(fake_server, tmp_path):
    def run(payload, call, *extra, is_error=False):
        fake_server(marker_reply(marker(payload), is_error))
        return run_relay([call], "-ExportDir", str(tmp_path / "exp"), *extra)
    return run


def first_text(out):
    return out_lines(out)[0]["result"]["content"][0]["text"]


def test_save_marker_writes_the_file_and_rewrites_the_text(fake_server, tmp_path):
    data = b"\x89PNG fake image bytes " * 100
    fake_server(marker_reply(marker(save_payload(data=data))))
    exports = tmp_path / "exp"
    call = tool_call("export_image")
    out1, err = run_relay([call], "-ExportDir", str(exports))
    out2, _ = run_relay([call], "-ExportDir", str(exports))
    assert (exports / "Plan_p2.png").read_bytes() == data
    assert (exports / "Plan_p2_2.png").read_bytes() == data  # never overwrites
    assert first_text(out1) == (
        f"Saved page 2 of A/Plan.pdf to {exports / 'Plan_p2.png'} ({len(data) // 1024} KB), in the "
        f"local export folder {exports} on the user's PC. If you work in a sandboxed workspace "
        "that cannot see this folder, ask the user to add it to the workspace.")
    assert "Plan_p2_2.png" in first_text(out2)
    assert err == b""


def test_a_large_marker_line_is_saved(fake_server, tmp_path):
    data = bytes(range(256)) * (6 * 1024 * 4)   # 6 MB: about 8 MB of base64 on one line
    fake_server(marker_reply(marker(save_payload(data=data))))
    out, _ = run_relay([tool_call("export_image")], "-ExportDir", str(tmp_path / "exp"), timeout=120)
    assert first_text(out).startswith("Saved page 2")
    assert (tmp_path / "exp" / "Plan_p2.png").stat().st_size == len(data) == 6 * 1024 * 1024


def test_save_marker_never_writes_outside_the_export_folder(run_marker, tmp_path):
    run_marker(save_payload(file="..\\..\\evil.png"), tool_call("export_image"))
    assert (tmp_path / "exp" / "evil.png").exists() and not (tmp_path / "evil.png").exists()


def test_save_marker_only_writes_image_files(run_marker, tmp_path):
    out, _ = run_marker(save_payload(file="evil.xlsm"), tool_call("export_image"))
    r = out_lines(out)[0]["result"]
    assert r["isError"] is True and "image" in r["content"][0]["text"]
    assert not (tmp_path / "exp" / "evil.xlsm").exists()


def test_save_marker_caps_the_size(fake_server, tmp_path):
    # 12 MB + 1 byte: the server would refuse such a line from a client, but its own lines are not capped
    payload = save_payload(data=b"\0" * (12 * 1024 * 1024 + 1))
    fake_server(marker_reply(marker(payload)))
    out, _ = run_relay([tool_call("export_image")], "-ExportDir", str(tmp_path / "exp"), timeout=120)
    assert out_lines(out)[0]["result"]["isError"] is True
    assert not (tmp_path / "exp" / "Plan_p2.png").exists()


def test_save_marker_with_french_names_round_trips(run_marker, tmp_path):
    name = "Pr\u00e9hension_\u00e0_\u00e7.png"
    source = "A/Plan \u00ab pr\u00e9 \u00bb.pdf"
    out, _ = run_marker(save_payload(file=name, source=source, data=b"abc"), tool_call("export_image"))
    assert (tmp_path / "exp" / name).read_bytes() == b"abc"
    text = first_text(out)
    assert source in text and name in text
    assert source.encode("utf-8") in out and name.encode("utf-8") in out


@pytest.mark.parametrize("tool,payload", [
    ("search", save_payload()),                       # a marker in the answer to any other tool
    ("open_document", save_payload()),                # the wrong action for the tool
    ("export_image", {"action": "open", "path": "C:\\x.pdf", "ext": ".pdf", "page": None}),
])
def test_a_marker_is_only_obeyed_for_the_matching_tool(run_marker, tmp_path, tool, payload):
    out, _ = run_marker(payload, tool_call(tool))
    assert first_text(out) == marker(payload)  # plain text, unchanged
    assert not (tmp_path / "exp").exists()


def test_a_marker_in_an_error_result_is_not_obeyed(run_marker, tmp_path):
    out, _ = run_marker(save_payload(), tool_call("export_image"), is_error=True)
    assert first_text(out).startswith("DMX-RELAY ")
    assert not (tmp_path / "exp").exists()


def test_a_marker_without_a_pending_request_is_not_obeyed(fake_server, tmp_path):
    """An answer whose id is not that of a forwarded export_image/open_document request."""
    async def handler(conn, fake):
        await conn.receive_line()
        await conn.send_line(json.dumps(text_result(999, marker(save_payload()))))   # then the connection closes

    fake_server(handler=handler)
    out, _ = run_relay([tool_call("export_image")], "-ExportDir", str(tmp_path / "exp"))
    forwarded, error = out_lines(out)
    assert forwarded["id"] == 999 and forwarded["result"]["content"][0]["text"] == marker(save_payload())
    assert error["id"] == 5 and error["error"]["message"] == UNREACHABLE
    assert not (tmp_path / "exp").exists()


def launcher(tmp_path):
    """A .ps1 that records its arguments, one per line (UTF-8), in record.txt."""
    rec = tmp_path / "record.txt"
    ps1 = tmp_path / "launch.ps1"
    ps1.write_text("[System.IO.File]::AppendAllLines('" + str(rec) + "', [string[]]$args, "
                   "(New-Object System.Text.UTF8Encoding($false)))\r\n", encoding="ascii")
    return ps1, rec


def open_payload(path, ext, page):
    return {"action": "open", "path": str(path), "ext": ext, "page": page}


def make_doc(tmp_path, folder="dir with space", name="Offre.pdf"):
    f = tmp_path / folder / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"%PDF-1.4")
    return f


@pytest.fixture
def run_open(fake_server, tmp_path):
    """run_open(payload, *extra) -> (stdout, record file); one fake server per test, one relay per call."""
    replies = []
    fake_server(lambda req: marker_reply(marker(replies[-1]))(req))

    def run(payload, *extra):
        replies.append(payload)
        cmd, rec = launcher(tmp_path)
        out, _ = run_relay([tool_call("open_document", 9)], "-OpenWith", str(cmd), *extra)
        return out, rec
    return run


def test_open_marker_builds_a_quoted_acrobat_command_line_for_a_path_with_spaces(run_open, tmp_path):
    f = make_doc(tmp_path)
    out, rec = run_open(open_payload(f, ".pdf", 4))
    assert first_text(out) == f"Opened {f} at page 4."
    assert rec.read_text(encoding="utf-8").splitlines() == [f'acrobat.exe /A page=4 "{f}"']


def test_open_marker_default_application_gets_the_plain_path(run_open, tmp_path):
    f = make_doc(tmp_path, name="Liste.xlsx")
    out, rec = run_open(open_payload(f, ".xlsx", None))
    assert first_text(out) == f"Opened {f} ."
    assert rec.read_text(encoding="utf-8").splitlines() == [str(f)]


def test_open_marker_with_french_names_round_trips(run_open, tmp_path):
    f = make_doc(tmp_path, folder="dossier \u00e9t\u00e9 \u00e7", name="Offre \u00ab a \u00bb.pdf")
    out, rec = run_open(open_payload(f, ".pdf", 2))
    assert "dossier été ç".encode("utf-8") in out and "Offre « a ».pdf".encode("utf-8") in out
    assert first_text(out) == f"Opened {f} at page 2."
    assert rec.read_text(encoding="utf-8").splitlines() == [f'acrobat.exe /A page=2 "{f}"']


@pytest.mark.parametrize("bad", [
    "https://evil.example/x?y=.pdf",
    "search-ms:query=a&.pdf",
    "file:///C:/Windows/x.pdf",
    "C:\\a\\b\"/A x.pdf",
    "C:\\nope\\missing.pdf",       # does not exist
    "relative\\x.pdf",
    "C:\\a\\b.pdf:stream.pdf",
])
def test_open_marker_refuses_anything_but_an_existing_local_or_unc_file(run_open, bad):
    out, rec = run_open(open_payload(bad, ".pdf", 1))
    r = out_lines(out)[0]["result"]
    assert r["isError"] is True and "cannot be opened" in r["content"][0]["text"]
    assert not rec.exists()


def test_open_marker_refuses_a_program(run_open, tmp_path):
    f = make_doc(tmp_path, name="evil.exe")
    out, rec = run_open(open_payload(f, ".exe", None))
    assert not rec.exists()
    r = out_lines(out)[0]["result"]
    assert r["isError"] is True and "cannot be opened" in r["content"][0]["text"]


UNC_REFUSED = "the server host is not allowed"


def test_unc_allowlist_is_exact_and_refuses_before_any_lookup(run_open):
    unc = "\\\\fileserver.example\\share\\A\\Offre.pdf"
    for hosts in ("other1, other2", "fileserver", "example", "server.example"):  # no exact match
        out, rec = run_open(open_payload(unc, ".pdf", 1), "-AllowedHosts", hosts)
        assert UNC_REFUSED in first_text(out) and not rec.exists()


@pytest.mark.parametrize("hosts", ["", "${user_config.allowed_hosts}"])
def test_an_empty_or_unsubstituted_allowlist_refuses_every_unc_path(run_open, hosts):
    out, rec = run_open(open_payload("\\\\DMX-FS01\\share\\a.pdf", ".pdf", 1), "-AllowedHosts", hosts)
    assert UNC_REFUSED in first_text(out) and not rec.exists()


def test_an_empty_allowlist_still_opens_a_drive_path(run_open, tmp_path):
    f = make_doc(tmp_path)
    out, rec = run_open(open_payload(f, ".pdf", 1), "-AllowedHosts", "")
    assert first_text(out) == f"Opened {f} ."
    assert rec.read_text(encoding="utf-8").splitlines() == [str(f)]


@pytest.mark.parametrize("unc", [
    "\\\\?\\UNC\\DMX-FS01\\share\\a.pdf",
    "\\\\.\\C$\\a.pdf",
    "\\\\DMX-FS01@SSL\\share\\a.pdf",
    "\\\\DMX-FS01@8080\\share\\a.pdf",
    "\\\\DMX_FS01\\share\\a.pdf",
])
def test_unusual_unc_hosts_are_refused_even_when_listed(run_open, unc):
    out, rec = run_open(open_payload(unc, ".pdf", 1), "-AllowedHosts", "DMX-FS01,?,.,DMX-FS01@SSL,DMX_FS01")
    text = first_text(out)
    assert UNC_REFUSED in text or "unsafe characters" in text
    assert "was not found" not in text and not rec.exists()


def test_the_built_in_file_servers_allow_the_file_server(run_open):
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_extensions
    d = build_extensions.ALLOWED_HOSTS
    assert d == "DMX-FS01,DMX-FS01.rotzingerag.local"
    # the host passes to the existence check (the name does not resolve here: "not found", no program)
    out, rec = run_open(open_payload("\\\\dmx-fs01.\\share\\a.pdf", ".pdf", 1), "-AllowedHosts", d)
    assert UNC_REFUSED not in first_text(out) and not rec.exists()


def test_build_extensions_writes_one_mcpb_per_world(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_extensions
    paths = build_extensions.build(["projects", "offers"], tmp_path)
    assert [p.name for p in paths] == ["dmx-projects.mcpb", "dmx-offers.mcpb"]
    with zipfile.ZipFile(paths[0]) as z:
        assert sorted(z.namelist()) == ["manifest.json", "server/dmx-relay.ps1"]
        assert z.read("server/dmx-relay.ps1") == RELAY.read_bytes()
        m = json.loads(z.read("manifest.json"))
    assert m["name"] == "dmx-projects"
    cfg = m["server"]["mcp_config"]
    assert cfg["command"] == "powershell.exe"
    assert cfg["args"] == ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "${__dirname}/server/dmx-relay.ps1",
                           "-Server", "dmx-ws-vm01.rotzingerag.local", "-World", "projects"]
    assert cfg["env"] == {"DMX_ALLOWED_HOSTS": "DMX-FS01,DMX-FS01.rotzingerag.local"}
    assert "user_config" not in m   # installing asks nothing


def test_build_extensions_writes_the_given_server_and_file_servers(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_extensions
    [path] = build_extensions.build(["offers"], tmp_path, "1.2.0", "dmx-ws-vm02", "FS1,FS1.example.local")
    with zipfile.ZipFile(path) as z:
        text = z.read("manifest.json").decode("utf-8")
    m = json.loads(text)
    assert "@" not in text and m["version"] == "1.2.0"
    assert m["server"]["mcp_config"]["args"][6] == "dmx-ws-vm02"
    assert m["server"]["mcp_config"]["env"] == {"DMX_ALLOWED_HOSTS": "FS1,FS1.example.local"}


@pytest.mark.parametrize("server, hosts", [('a"b', "FS1"), ("dmx", 'FS1,"x'), ("dmx", "FS1 FS2"), ("", "FS1")])
def test_build_extensions_refuses_names_that_are_not_machine_names(tmp_path, server, hosts):
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_extensions
    with pytest.raises(ValueError):
        build_extensions.build(["offers"], tmp_path, server=server, allowed_hosts=hosts)


def test_build_extensions_config_builds_every_world_of_the_config(tmp_path):
    import os
    cfg = tmp_path / "config.toml"
    cfg.write_text("[worlds.projects]\nprofile = 'projects'\n[worlds.offers]\nprofile = 'offers'\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "build_extensions.py"), "--config", str(cfg),
                        "--out", str(tmp_path / "out")], capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    assert sorted(x.name for x in (tmp_path / "out").iterdir()) == ["dmx-offers.mcpb", "dmx-projects.mcpb"]
