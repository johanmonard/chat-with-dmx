# Central Server over Named Pipes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the central server's HTTP + NTLM front door with Windows named pipes (one per world), keeping everything behind it.

**Architecture:** A new `pipes.py` accepts pipe connections (pywin32), reads the caller's Windows token once per connection and hands each connection to a handler with its `Caller`. `central.py` runs one MCP session per connection on the world's existing MCPServer and feeds the caller to the existing seam `request_caller(ctx)`. The PowerShell relay copies lines both ways between Claude Desktop's stdio and the pipe.

**Tech Stack:** Python (anyio 4.15, mcp 2.3.0, pywin32 312), Windows PowerShell 5.1, pytest.

**Spec:** `docs/superpowers/specs/2026-11-30-central-pipes-design.md` (and, for everything behind the front door, `docs/superpowers/specs/2026-11-27-central-server-design.md`).

## Global Constraints

- Windows only. Python venv `C:/dmx-rag/venv`; run tests with `PYTHONPATH=src C:/dmx-rag/venv/Scripts/python.exe -m pytest ... -q -p no:cacheprovider`.
- Pipe names exactly: `dmx-docs-<world>` per world, `dmx-docs-whoami` for the identity check. Tests use their own unique names (`dmx-test-<uuid>`).
- Pipe security: Authenticated Users (S-1-5-11) read data + write data only (never FILE_CREATE_PIPE_INSTANCE, 0x4); SYSTEM and the server's own user full control; Anonymous (S-1-5-7) denied. First instance created with FILE_FLAG_FIRST_PIPE_INSTANCE.
- Identity: read the first line, then ImpersonateNamedPipeClient → OpenThreadToken(TOKEN_QUERY) → RevertToSelf, and only then any account-name lookup. Never act as the caller.
- Exact texts: refused account `Your Windows account is not accepted by the dmx server.`; busy `The dmx server is busy (too many connections). Try again in a minute.`; unreachable `The dmx server (<server>) cannot be reached. Check the network or ask IT.`; no caller `Not signed in.` (existing `central.NOT_SIGNED_IN`).
- `[central]` defaults: `max_connections = 50` (per world), `first_line_seconds = 30`, `admin_port = 8766`, `workers = 4`, `busy_seconds = 30`, `caller_cache_seconds = 300`. Keys `port`, `certfile`, `keyfile` are ignored with one warning line.
- Unchanged behaviour: Gate, World, AccessPool, NO_RIGHTS, relay markers and the 8 MB export cap, offer_verify rules, the loopback admin listener (pause/resume), one log line per call with no arguments, logs never contain tokens.
- Each existing file keeps its line endings (search.py, config.py, server.py, README.md, scripts/dmx.ps1 are CRLF); new files LF. Relay output UTF-8 without BOM.
- Never log tool arguments or token contents.

## Review Focus

1. **Many idle connections.** Every colleague keeps one connection per world open all day. 45 idle connections (more than anyio's default 40 worker threads) must not stop a new connection or a tool call → Task 2 test `test_idle_connections_do_not_block_a_new_one`, Task 3 test `test_idle_sessions_do_not_block_a_tool_call`.
2. **A client that connects and sends nothing.** It must be dropped after `first_line_seconds`, freeing its instance → Task 2 `test_a_silent_client_is_closed_after_the_first_line_timeout`.
3. **The server restarts while relays are connected.** The relay answers its pending requests with an error and exits → Task 4 `test_the_pipe_breaking_errors_pending_requests_and_exits`.
4. **An 8 MB export marker on one line** passes the server transport and the relay → Task 2 `test_an_8_mb_line_round_trips`, Task 4 `test_a_large_marker_line_is_saved`.
5. **French text** round-trips in both directions → Task 2 `test_french_text_round_trips`, Task 4 existing `test_french_text_round_trips` (rewired).

---

### Task 1: Sign-in policy in a neutral module

**Files:**
- Create: `src/dmx_docs/signin.py`
- Modify: `src/dmx_docs/ntlm.py` (import from signin instead of defining; deleted in Task 3)
- Test: `tests/test_signin.py`

**Interfaces:**
- Produces:
  - `primary_domain_sid() -> str | None` (moved from ntlm.py unchanged)
  - `class Refused(Exception)` (message is the reason, for the log)
  - `signed_in_user(token, domain_sid: str) -> str` (moved `_signed_in_user`, same rules: primary-domain accounts only, no anonymous S-1-5-7, no domain Guest RID 501, Authenticated Users S-1-5-11 enabled, no Guests S-1-5-32-546; returns the user SID; raises `Refused`)
  - `allowed_domain(configured: str | None) -> str | None` (configured, else `primary_domain_sid()`; `None` means refuse everyone)
  - `class CallerCache: __init__(self, seconds: float, clock=time.monotonic, max_size: int = 1024)`, `get(self, sid: str) -> Caller | None`, `put(self, sid: str, caller: Caller) -> None` (TTL + LRU, own lock; the logic of NtlmAuth's `_cached_caller/_remember_caller`)
  - `caller_from_token(token, admins: list[str], domain_sid: str | None, cache: CallerCache) -> Caller` (raises `Refused` when `domain_sid` is None or `signed_in_user` refuses; cache hit by user SID, else `Caller.from_token_handle(token, admins)` and put)

- [ ] **Step 1: Write the failing tests** in `tests/test_signin.py` (port the policy/cache tests of `tests/test_ntlm.py`: `test_callers_are_cached_by_sid_for_cache_seconds`, `test_the_default_domain_is_this_machines_ad_domain`, `test_a_login_outside_the_ad_domain_gets_401`, `test_no_ad_domain_known_gets_401`, `test_make_caller_failure_gets_401`, `test_logs_never_contain_tokens`) as:
  - `test_cache_returns_the_caller_until_it_expires`: fake clock; `put("S-1-5-21-1-2-3-1001", c)`; `get` is `c` at +299 s, `None` at +301 s.
  - `test_cache_is_bounded`: `max_size=2`, three puts → the first is gone.
  - `test_allowed_domain_defaults_to_this_machine`: `allowed_domain(None) == primary_domain_sid()`; `allowed_domain("S-1-5-21-9-9-9") == "S-1-5-21-9-9-9"`.
  - `test_own_token_is_accepted_in_its_own_domain` (skip when `primary_domain_sid()` is None): process token → `signed_in_user(token, primary_domain_sid())` returns the process user SID.
  - `test_own_token_is_refused_for_another_domain`: `pytest.raises(Refused)` with `"S-1-5-21-1-2-3"`.
  - `test_anonymous_token_is_refused`: `ImpersonateAnonymousToken(GetCurrentThread())`, `OpenThreadToken`, `RevertToSelf`, then `Refused`.
  - `test_no_domain_refuses_everyone`: `caller_from_token(token, [], None, cache)` raises `Refused`.
  - `test_caller_from_token_uses_the_cache`: monkeypatch `Caller.from_token_handle` to count; two calls → one lookup.

- [ ] **Step 2: Run** `pytest tests/test_signin.py` — FAIL (module missing).
- [ ] **Step 3: Implement** `signin.py`; make `ntlm.py` import these names (its own tests keep passing).
- [ ] **Step 4: Run** `pytest tests/test_signin.py tests/test_ntlm.py` — PASS.
- [ ] **Step 5: Commit** `Sign-in policy and caller cache in signin.py`.

---

### Task 2: Pipe transport

**Files:**
- Create: `src/dmx_docs/pipes.py`
- Test: `tests/test_pipes.py`

**Interfaces:**
- Consumes: Task 1 `Refused`, `caller_from_token`, `CallerCache`.
- Produces:
  - `REFUSED = "Your Windows account is not accepted by the dmx server."`
  - `class Connection`: attributes `caller: Caller`, `first_line: str`; `async receive_line(self) -> str | None` (None at end; the first call returns `first_line`), `async send_line(self, line: str) -> None` (adds `"\n"`, UTF-8), `async aclose(self) -> None`.
  - `def token_identify(admins: list[str], domain_sid: str | None, cache: CallerCache) -> Callable[[int], Caller]` — returns `identify(handle)`: impersonate the pipe client, open the thread token, revert (always, in `finally`), then `caller_from_token`.
  - `async def serve_pipe(name: str, handler: Callable[[Connection], Awaitable[None]], identify: Callable[[int], Caller], *, max_connections: int = 50, first_line_seconds: float = 30, task_status=anyio.TASK_STATUS_IGNORED) -> None` — runs until cancelled; `task_status.started()` once the first instance exists; raises `RuntimeError` naming the pipe when the name is already taken; a refused/failed identity answers the first line with one JSON-RPC error (`code -32000`, message `REFUSED`, the first line's `id`, `null` when it has none) and closes.
  - `def error_line(request_line: str, message: str) -> str` (JSON-RPC error for that request's id).
  - `def pipe_security() -> win32security.SECURITY_ATTRIBUTES` per Global Constraints.

How the blocking I/O meets anyio is the implementer's choice; the tests below fix the behaviour. Per connection the caller is fixed for its lifetime. Never use anyio's default thread limiter for blocking pipe reads.

- [ ] **Step 1: Write the failing tests** (helper `client(name)` opening `\\.\pipe\<name>` with `win32file.CreateFile` in byte mode, `send(line)`, `read_line()`; helper `fake_identify(*callers)` returning callers in connection order):
  - `test_a_line_round_trips`: echo handler; client sends `{"id":1}` → reads it back.
  - `test_french_text_round_trips`: `"Préhenseur à ventouses — été"`.
  - `test_an_8_mb_line_round_trips`: 8 MB + 1 KB ASCII line echoed intact.
  - `test_the_real_identity_is_this_process_user`: `token_identify([], primary_domain_sid(), CallerCache(300))` (skip when no domain); handler replies `conn.caller.label`; equals `Caller.from_token([]).label`.
  - `test_two_connections_each_keep_their_own_caller`: callers A and B; interleave 10 messages on each; every reply names its own caller.
  - `test_idle_connections_do_not_block_a_new_one`: `max_connections=60`; open 45 clients that send one line and then stay silent; a 46th echoes within 5 s.
  - `test_a_refused_identity_gets_one_error_and_the_connection_closes`: identify raises `Refused("x")`; client sends `{"jsonrpc":"2.0","id":7,"method":"initialize"}` → `{"jsonrpc":"2.0","id":7,"error":{"code":-32000,"message":REFUSED}}`, then end of pipe; handler never called.
  - `test_a_silent_client_is_closed_after_the_first_line_timeout`: `first_line_seconds=0.5`, `max_connections=1`; silent client is closed; a new client then connects and echoes.
  - `test_a_second_server_on_the_same_name_does_not_start`: second `serve_pipe` raises `RuntimeError` containing the name.
  - `test_over_max_connections_the_client_gets_busy`: `max_connections=2`; third `CreateFile` fails with `winerror == 231` (ERROR_PIPE_BUSY).
  - `test_pipe_security_allows_read_write_only_and_denies_anonymous`: DACL of `pipe_security()`: allow ACE for S-1-5-11 with mask having 0x1 and 0x2 and not 0x4; deny ACE for S-1-5-7.
  - `test_cancelling_the_server_closes_its_connections`: cancel → `serve_pipe` returns within 5 s; the connected client reads end of pipe.
  - `test_logs_never_contain_the_line_contents`: caplog during a round trip with a secret string → secret absent.
- [ ] **Step 2: Run** `pytest tests/test_pipes.py` — FAIL.
- [ ] **Step 3: Implement** `pipes.py`.
- [ ] **Step 4: Run** `pytest tests/test_pipes.py tests/test_signin.py` — PASS (run twice to catch flakiness).
- [ ] **Step 5: Commit** `Named-pipe transport with per-connection Windows identity`.

---

### Task 3: Central server over pipes; HTTP front door removed

**Files:**
- Modify: `src/dmx_docs/central.py`, `src/dmx_docs/cli.py`, `src/dmx_docs/config.py`, `config.example.toml`
- Delete: `src/dmx_docs/ntlm.py`, `tests/test_ntlm.py`
- Test: `tests/test_central.py` (harness rewritten), `tests/test_central_relay_actions.py` (imports updated)

**Interfaces:**
- Consumes: Task 2 `serve_pipe`, `Connection`, `token_identify`; Task 1 `CallerCache`, `allowed_domain`.
- Produces:
  - `central.build_worlds(config_path: Path, worlds: list[str] | None = None) -> tuple[dict[str, World], dict[str, MCPServer], Config]` — the per-world part of today's `build_app` (acl check, memory refusal, `World`, `load_vectors`, `build_server(cfg, central=True, world=world)`); returns served worlds, their MCP servers, the first world's config.
  - `central.request_caller(ctx) -> Caller | None` — now reads the connection's caller (fail closed); HTTP `request.state` path removed.
  - `async central.serve(config_path: Path, worlds: list[str] | None = None, *, identify: Callable[[int], Caller] | None = None, pipe_prefix: str = "dmx-docs-", task_status=anyio.TASK_STATUS_IGNORED) -> None` — serves every world on `<pipe_prefix><world>`, the whoami pipe on `<pipe_prefix>whoami` (one JSON line `{"caller": label, "admin": bool, "groups": n, "not_served": {...}}`, then close), and the admin listener on `admin_port`; `identify=None` → `token_identify(first.access_admins, allowed_domain(first.access_domain_sid), CallerCache(first.central_caller_cache_seconds))`; `task_status.started()` when all pipes exist.
  - `Config.central_max_connections: int = 50`, `Config.central_first_line_seconds: float = 30`; `central_port`, `central_certfile`, `central_keyfile` removed; old keys → one warning naming them.
  - CLI `serve-all [--worlds A,B]` → `anyio.run(central.serve, ...)`; `--host/--port` removed; help: `run the central server: every world on a named pipe (\\<machine>\pipe\dmx-docs-<world>), each person answered with their own rights`.
- Removed: `build_app`, `RefuseOrigin`, `NO_HOST_CHECK`, `HTTP_WARNING`, `_whoami` route, the Starlette main app. Kept: `build_admin_app`, `_start_admin`, `_is_loopback`, `ADMIN_HEADER`, pause/resume.

- [ ] **Step 1: Rewrite the harness and tests first.** New fixture `central_pipes(two_worlds, callers...)` starting `central.serve` in a background thread/portal with `pipe_prefix="dmx-test-<uuid>-"` and an `identify` returning the injected caller; helper `session(world)` opens the pipe, sends `initialize` + `notifications/initialized`, and `call(tool, args)` returns the result. Keep (re-pointed to pipes) the tests listed as R/K in the map: `test_each_world_answers_at_its_own_path` (→ `..._on_its_own_pipe`), `test_a_search_is_answered_with_the_injected_caller`, `test_no_caller_is_refused`, `test_busy_when_all_workers_are_taken`, `test_log_line_has_world_tool_caller_and_no_arguments`, `test_a_failing_call_logs_no_argument_and_answers_as_in_local_mode`, `test_tool_schemas_are_unchanged_in_central_mode`, `test_a_central_call_without_http_request_is_not_signed_in` (→ `..._without_a_connection_...`), `test_access_is_taken_from_the_pool_once_per_call`, `test_central_settings_reach_the_pools_and_the_sign_in`, `test_central_defaults` (asserts the new defaults), `test_only_the_chosen_worlds_are_served`, `test_a_world_without_acl_is_refused_at_start`, `test_the_central_fixed_caller_reads_nothing`, `test_a_world_without_enough_memory_is_not_served`, `test_vector_file_bytes_counts_the_current_vector_files`, all pause/resume tests, and the admin tests that do not use the main app (`test_admin_from_another_address_is_refused`, `test_admin_needs_the_custom_header_and_refuses_a_browser_origin`, `test_the_admin_listener_runs_in_the_server_on_loopback_only`, `test_the_server_does_not_start_when_the_admin_port_is_taken`, `test_admin_unknown_world_is_404`). Delete: `test_whoami_reports_the_caller` (replaced), `test_cli_serve_all_runs_uvicorn_without_proxy_headers`, `test_cli_serve_all_serves_https_with_a_certificate`, `test_the_main_app_does_not_serve_the_admin_routes_and_signs_in_first`, `test_the_main_listener_refuses_a_browser_origin_before_the_sign_in`, `test_cli_serve_all_passes_the_admin_port` (replaced). New:
  - `test_two_sessions_with_different_callers_get_their_own_results`: callers allowed / not allowed on a folder; the same search on two open sessions returns different hits.
  - `test_idle_sessions_do_not_block_a_tool_call`: 45 open initialized sessions; a 46th session's `index_status` answers within 10 s.
  - `test_whoami_pipe_reports_the_caller`: reads `{"caller": ..., "admin": false, "groups": n, "not_served": {}}`.
  - `test_old_http_keys_are_ignored_with_a_warning`: config with `port`, `certfile` → loads, one warning naming both.
  - `test_cli_serve_all_runs_the_pipe_server`: monkeypatch `central.serve`; `serve-all --worlds projects` calls it with `["projects"]`.
  - `test_cli_serve_all_has_no_host_or_port`: `--port 1` → argparse error.
  Update `tests/test_central_relay_actions.py` to the new harness (same test names).
- [ ] **Step 2: Run** `pytest tests/test_central.py tests/test_central_relay_actions.py` — FAIL.
- [ ] **Step 3: Implement**; delete `ntlm.py` and `tests/test_ntlm.py`; update `config.example.toml` `[central]` block (no port/cert keys; `max_connections`, `first_line_seconds` documented).
- [ ] **Step 4: Run** `pytest tests/test_central.py tests/test_central_relay_actions.py tests/test_pipes.py tests/test_signin.py tests/test_access_per_request.py tests/test_config*.py` — PASS; `grep -rn "ntlm\|NtlmAuth\|central_port\|certfile" src/ tests/` → nothing outside the warning for old keys.
- [ ] **Step 5: Commit** `Central server serves every world on a named pipe; HTTP and NTLM removed`.

---

### Task 4: Relay over the pipe

**Files:**
- Modify: `relay/dmx-relay.ps1`, `relay/manifest.template.json`, `scripts/build_extensions.py` (only if the template change needs it)
- Test: `tests/test_relay.py` (harness rewritten)

**Interfaces:**
- Consumes: Task 2 `serve_pipe` (the test's fake server is `serve_pipe` with a scripted handler and a fake `identify`); Task 3 whoami line format.
- Produces: relay parameters `-Server <machine>` (default `dmx-ws-vm01`), `-World <name>`, `-PipePrefix` (default `dmx-docs-`, test hook), `-ExportDir`, `-OpenWith`, `-AllowedHosts`, `-WhoAmI`; `-Url` removed. Opens `\\<Server>\pipe\<PipePrefix><World>` with `NamedPipeClientStream(Server, name, InOut, Asynchronous, Identification)`, connect timeout 10 s; one loop waiting on both `stdin.ReadLineAsync()` and `pipe.ReadLineAsync()` (`[Threading.Tasks.Task]::WaitAny`), no extra runspaces. Manifest: `user_config.server` (title `dmx server`, default `dmx-ws-vm01`, required), `server_url` removed; args `["-NoProfile","-ExecutionPolicy","Bypass","-File","${__dirname}/server/dmx-relay.ps1","-Server","${user_config.server}","-World","@WORLD@"]`; env `DMX_ALLOWED_HOSTS` unchanged.

- [ ] **Step 1: Rewrite the harness and tests first.** Fixture `fake_server(handler)` runs `serve_pipe("dmx-test-<uuid>-<world>", handler, fake_identify)` in a background thread; `run_relay(lines, *extra)` runs the real relay with `-Server . -World <world> -PipePrefix dmx-test-<uuid>-` and closes stdin after the input. Keep (re-pointed): `test_request_and_response_pass_through_unchanged`, `test_french_text_round_trips`, `test_notification_writes_nothing`, every save/open/allowlist marker test, `test_the_manifest_default_allows_the_file_server`, `test_build_extensions_writes_one_mcpb_per_world` (asserts the new args and `user_config.server` default `dmx-ws-vm01`, no `server_url`), `test_build_extensions_config_builds_every_world_of_the_config`. Delete: `test_requests_bypass_the_system_proxy`, `test_401_gives_the_login_message`, `test_other_http_error_gives_the_code`, `test_a_redirect_is_an_error_not_followed`, `test_relay_signs_in_with_ntlm_against_the_central_server`. New:
  - `test_unreachable_server_gives_a_jsonrpc_error_with_the_id`: no such pipe → error with the request id and the unreachable text naming the server.
  - `test_access_denied_gives_the_account_message`: a test pipe whose DACL denies the current user → error with `REFUSED` text.
  - `test_busy_gives_the_busy_message`: `max_connections=1` held by another client → busy text.
  - `test_server_messages_without_a_request_pass_through`: handler sends a `notifications/message` before any reply → it appears on stdout.
  - `test_replies_can_come_out_of_order`: handler answers id 2 before id 1 → both forwarded, markers still matched by id.
  - `test_the_pipe_breaking_errors_pending_requests_and_exits`: handler closes after reading request id 5 → stdout has an error for id 5; the relay exits (non-zero) within 10 s.
  - `test_a_large_marker_line_is_saved`: a save marker carrying a 6 MB PNG payload on one line (about 8 MB of base64) → the file is written with the right size.
  - `test_the_relay_connects_at_identification_level`: server-side handler impersonates the client and records the token's impersonation level → `SecurityIdentification`.
  - `test_whoami_prints_the_answer`: fake `dmx-test-<uuid>-whoami` pipe answering one JSON line → printed, exit 0; no pipe → exit 1.
- [ ] **Step 2: Run** `pytest tests/test_relay.py` — FAIL.
- [ ] **Step 3: Implement** the relay and manifest.
- [ ] **Step 4: Run** `pytest tests/test_relay.py` — PASS (twice).
- [ ] **Step 5: Commit** `Relay talks to the central server over its named pipe`.

---

### Task 5: Operations: dmx.ps1, launcher, README

**Files:**
- Modify: `scripts/dmx.ps1`, `scripts/launchers/9 - Central server.cmd`, `README.md` (section "7. Central server (VM)")
- Delete: `scripts/pipe-whoami-test.ps1` (untracked proof of concept, replaced by `check-signin`)
- Test: `tests/test_dmx_ps1.py`

**Interfaces:**
- Consumes: Task 4 relay `-WhoAmI -Server -World` parameters.
- Produces: command `check-signin` replacing `check-ntlm` (ValidateSet, `$needsWorld` list, usage text): runs `relay\dmx-relay.ps1 -WhoAmI -Server $env:COMPUTERNAME -World <first acl world, else projects>`; failure → `The sign-in test failed (see above).` and the relay's exit code. Usage text for `serve-all`: `serves every world on a named pipe (\\<this machine>\pipe\dmx-docs-<world>), each person answered with their own Windows rights`.

- [ ] **Step 1: Tests first** in `tests/test_dmx_ps1.py`: rename the check-ntlm tests to `test_check_signin_runs_the_relay_against_this_machine` (asserts `-WhoAmI -Server <COMPUTERNAME> -World <acl world>` reach the relay stub), `test_check_signin_without_an_acl_world_tries_projects`, `test_check_signin_fails_when_the_relay_fails`; delete `test_check_ntlm_uses_https_and_the_port_of_the_central_table`; add `test_check_ntlm_is_gone` (unknown command → non-zero exit). Pull/pause tests and serve-all tests unchanged.
- [ ] **Step 2: Run** `pytest tests/test_dmx_ps1.py` — FAIL.
- [ ] **Step 3: Implement** dmx.ps1; launcher 9 rem lines (`\\<machine>\pipe\dmx-docs-<world>`, signed in with Windows file sharing; runs until stopped; scheduled task at startup); README section 7 rewritten:
  - intro: pipes over Windows file sharing, no extra port, Kerberos chosen by Windows;
  - `[central]` settings: `max_connections`, `first_line_seconds`, `admin_port`, `workers`, `busy_seconds`, `caller_cache_seconds`;
  - steps: DMX_RAG_LOCAL (unchanged); scheduled task (unchanged; note that dmx.datahub is a local administrator of the VM through `G_DMX_LAdmin_DMX-ws-vm01`, so no "Log on as a batch job" request); optional encryption `Set-SmbServerConfiguration -EncryptData $true` (applies to every share of the VM; old SMB1/2 clients refused); nightly updates (unchanged); sign-in test `dmx.ps1 check-signin` on the VM and `dmx-relay.ps1 -WhoAmI -World projects` from a PC; extensions (asks for the server name, default `dmx-ws-vm01`);
  - things to know: domain accounts only; one SMB account per server (a PC with a VM share mapped as another account is served with that account's rights); a group change applies when Claude Desktop restarts; delete the NTLM, reverse-proxy, NTLMv2 and HTTP-on-LAN notes;
  - still to check on a real PC: installing a .mcpb with a .ps1 entry point; opening a PDF at a page and exporting a picture through the relay.
- [ ] **Step 4: Run** `pytest tests/test_dmx_ps1.py` — PASS; `grep -n "NTLM\|8765\|certfile\|check-ntlm" README.md scripts/dmx.ps1 "scripts/launchers/9 - Central server.cmd"` → only README line 63 (the config page on 127.0.0.1:8765, unrelated).
- [ ] **Step 5: Commit** `dmx.ps1 check-signin, launcher and README for the pipe server`.
