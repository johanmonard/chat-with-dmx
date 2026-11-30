# Central server over named pipes — design

Date: 2026-11-30. Replaces the HTTP + NTLM front door of the central server
(`docs/superpowers/specs/2026-11-27-central-server-design.md`); everything behind
the front door stays.

## Why

IT will not configure Kerberos or NTLM for us and will not open a firewall port
or issue a certificate. The HTTP front door needed all four (port 8765, NTLMv2
policy, certificate, batch-logon right). Windows file sharing (SMB, TCP 445) is
already open to every domain PC and already signs people in with Kerberos.
Named pipes travel over it: `\\dmx-ws-vm01\pipe\<name>`.

Tested on 2026-11-30 with `scripts/pipe-whoami-test.ps1`: a non-admin
colleague's PC opened a pipe on dmx-ws-vm01; the server saw their account
(Kerberos: "Authentication authority asserted identity") and every group. The
test also showed that account names cannot be looked up while impersonating at
identification level: read the SIDs, revert, then look up.

## Goals

- Colleagues' Claude Desktop reaches every world on the VM with no IT change.
- Each person is answered with their own rights, from their Windows token.
- Nothing listens on the network except what SMB already offers.

Non-goals: keeping HTTP as a second front door; reconnecting a broken session
inside the relay; serving machines outside the domain.

## Approaches considered

1. **Named pipes over SMB (chosen).** No firewall, no auth configuration, real
   token with groups, optional encryption by a VM-local setting.
2. HTTP + NTLM (built 2026-11-27). Needs four things from IT; refused.
3. Each PC reads the index from Y: directly. 11 s median per search, and Y:
   would have to be readable by everyone.
4. Request/answer files in a share. Slow, polling, fragile.

## Design

### Server (`dmx-docs serve-all`, same command name)

- One pipe per served world: `\\.\pipe\dmx-docs-<world>`, plus
  `\\.\pipe\dmx-docs-whoami` (answers one JSON line about the caller, then
  closes; replaces `/_whoami`).
- Pipe security: Authenticated Users read/write (no create-instance right),
  SYSTEM and the server's own account full control, Anonymous denied. The first
  instance is created with FILE_FLAG_FIRST_PIPE_INSTANCE: if another process
  already owns the name, the server refuses to start.
- At most `[central] max_connections` (default 50) connections per world
  (pipe instance limit). A client over the limit is told the server is busy.
- One connection = one MCP session (as stdio): the world's existing MCPServer
  runs its lowlevel `run()` over the pipe's text streams. Messages are one JSON
  line each; lines up to the 8 MB export marker must pass.
- Identity, once per connection, after the first message is read:
  ImpersonateNamedPipeClient → OpenThreadToken(TOKEN_QUERY) → RevertToSelf →
  the sign-in policy (below) → `Caller.from_token_handle(token, admins)` (cached
  per user SID for `caller_cache_seconds`). Name lookups happen after the
  revert. A group change takes effect at the next connection (Claude Desktop
  restart).
- Sign-in policy, moved unchanged from `ntlm.py` to a neutral module: only
  accounts of the machine's primary AD domain (or `[access] domain_sid`), never
  anonymous or guest, Authenticated Users required. Refused or failed → the
  client gets one JSON-RPC error ("Your Windows account is not accepted by the
  dmx server.") for its first request and the connection closes.
- The caller reaches the tools through the existing seam
  `central.request_caller(ctx)`, now fed from the connection (per-connection
  context), not from an HTTP request. Fail closed: no caller → "Not signed in."
- Unchanged: World, Gate (4 workers, 30 s busy), AccessPool, NO_RIGHTS,
  relay markers and the 8 MB export cap, offer_verify rules, the shared model,
  IVF, memory refusal, one log line per call without arguments.
- Pause/resume: unchanged, still the loopback HTTP admin listener on
  127.0.0.1:`admin_port` (8766) driven by `dmx.ps1 pull`.
- Removed: the main HTTP listener and its app (Starlette mount, RefuseOrigin,
  NO_HOST_CHECK, HTTP warning), `ntlm.py`'s NTLM handshake, `[central] port`,
  `certfile`, `keyfile`, `serve-all --host/--port`. Old keys in a config are
  ignored with one warning line.

### Relay (`relay/dmx-relay.ps1`, Windows PowerShell 5.1)

- Opens `\\<server>\pipe\dmx-docs-<world>` once with identification level
  (the server can read the token, never act as the person), then copies lines
  both ways until either side closes: stdin → pipe, pipe → stdout. Messages can
  flow in both directions at any time (no more one-reply-per-line).
- Keeps, unchanged in behaviour: pending export_image/open_document ids, marker
  handling only for its own pending request ids and never on isError, image-only
  saves with the 12 MB cap, the fail-closed UNC allowlist, quoted launches.
- Errors as JSON-RPC errors with the request id: server not reachable, account
  not accepted (access denied), busy (all instances taken). When the pipe
  breaks, pending requests get an error and the relay exits.
- `-WhoAmI` reads `dmx-docs-whoami` and prints the answer.
- Manifest: `user_config.server` (machine name, default `dmx-ws-vm01`) replaces
  `server_url`; arguments `-Server ${user_config.server} -World <world>`.

### Operations

- `dmx.ps1 check-ntlm` becomes `check-signin` (runs the relay's `-WhoAmI`
  against this machine).
- README section 7 rewritten: no firewall, certificate or NTLM steps; one
  optional step to turn on SMB encryption on the VM
  (`Set-SmbServerConfiguration -EncryptData $true`, applies to all its shares);
  the scheduled task needs no extra right while dmx.datahub is a local
  administrator of the VM (it is, through `G_DMX_LAdmin_DMX-ws-vm01`).
- Known behaviour to document: a PC that already has a share on the VM mapped
  under another account is served with that account's rights (one SMB
  credential per server).

## Left to the builder

How the blocking pipe I/O meets the async MCP session (threads, limiter
sizes), shutdown, and the exact per-connection context mechanism — provided the
tests show: two concurrent connections each see only their own caller; an idle
connection never blocks other connections or the Gate; an 8 MB line passes; a
second server on the same pipe name refuses to start.
