"""serve-all: every world in one process (the central server on the VM), each on its own named pipe.

Colleagues reach \\\\<machine>\\pipe\\dmx-docs-<world> over Windows file sharing (pipes.py). Each connection is
signed in from the client's Windows token, and is one MCP session of the world's MCP server (build_server,
central mode), as over stdio: one JSON message per line each way. The connection is bound to the
session's tasks (CONNECTION, set before the session starts). A tool call first signs the connection in
again when its last sign-in is [central] caller_cache_seconds old (a disabled account or a removed group
is seen then; refused: that call answers REFUSED and the connection closes); it then runs in a worker
thread of one pool shared by every world, as the connection's caller. \\\\<machine>\\pipe\\dmx-docs-whoami
answers one line about the caller, then closes. Pause/resume of a world (its nightly update) stays on a
loopback HTTP listener (127.0.0.1:[central] admin_port).

Fail closed: a tool call without a signed-in caller is refused ("Not signed in."), and a world's tools
are built with a caller that reads nothing, never with the service account's identity. Only worlds with
access = "acl" are served.

Logs: one line per tool call with world, tool, caller, duration and outcome; never the arguments. The
MCP library's own log of a failing tool (its error text and traceback, which can hold a path or words
asked for) is silenced.
"""

from __future__ import annotations

import collections
import contextvars
import ctypes
import functools
import ipaddress
import inspect
import json
import logging
import os
import queue
import sqlite3
import threading
import time
import tomllib
import typing
from contextlib import closing
from pathlib import Path
from typing import Callable

import anyio
import anyio.to_thread
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

try:  # mcp >= 2
    from mcp.server.mcpserver import Context
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import Context
    from mcp.server.fastmcp.exceptions import ToolError

from . import pipes, sources, store
from .access import Caller
from .config import Config, load_config
from .pipes import Connection, serve_pipe
from .signin import CallerCache, Refused, allowed_domain
from .tools import DocTools

log = logging.getLogger("dmx_docs.central")

NOT_SIGNED_IN = "Not signed in."
BUSY = "The server is busy, try again in a minute."
NO_MEMORY = "not enough memory"
UPDATING = "This world is being updated, try again in a few minutes."
PAUSE_WAIT_SECONDS = 120.0   # how long a pause waits for the running calls of the world
WARM_BLOCK_BYTES = 16 * 1024 * 1024  # the cache warmer reads this much at a time
WARM_STOP_SECONDS = 30.0     # how long a pause waits for the cache warmer to close the world's files
WARM_MARGIN_BYTES = 2 * 1024 ** 3  # memory the cache warmer leaves free
MAX_PAUSE_SECONDS = 4 * 3600.0  # a world paused longer reopens by itself (an update that never resumed it)
ADMIN_HEADER = "x-dmx-admin"   # a custom header: a browser cannot send it cross-origin without a preflight
GB = 1024 ** 3
WHOAMI = "whoami"              # the pipe <prefix>whoami
REFUSED_CLOSE_SECONDS = 10.0   # a connection whose new sign-in was refused closes at the latest this long after
CANCELLED_KEPT = 64            # the last request ids a client cancelled, remembered per connection

# The fixed caller of every central DocTools: no SID at all, so no reading rule lets it read anything
# (not even rules naming Everyone). Only used if a tool body ever ran outside a request.
NO_RIGHTS = Caller(frozenset(), False, "nobody")

class Bound:
    """The pipe connection of an MCP session, as its tool calls see it: the connection (its caller), how
    old its identification may get before a tool call identifies it again, and, once that was refused,
    the id of the request whose answer is the last frame before the connection closes.

    A refused request the client cancels is never answered (MCP drops the answer of a cancelled request):
    the connection then closes at once (close_now), and in any case at most REFUSED_CLOSE_SECONDS after
    the refusal."""

    def __init__(self, conn: Connection, max_age: float):
        self.conn = conn
        self.max_age = max_age
        self.close_after: object = None   # request id answered with REFUSED (None: close after the next frame)
        self.closing = False
        self.refused = anyio.Event()      # set with closing
        self.close_now = anyio.Event()    # the REFUSED answer will never be written: close at once
        self.cancelled: collections.deque[str] = collections.deque(maxlen=CANCELLED_KEPT)  # ids the client cancelled

    def refuse(self, request_id: object, answered: bool = True) -> None:
        """The new identification was refused: no tool call runs any more, and the connection closes after
        the answer to request_id (at once when that request is not going to be answered)."""
        self.closing, self.close_after = True, request_id
        if not answered or (request_id is not None and str(request_id) in self.cancelled):
            self.close_now.set()
        self.refused.set()

    def client_cancelled(self, request_id: object) -> None:
        """The client sent notifications/cancelled for request_id (compared as text, as MCP does)."""
        self.cancelled.append(str(request_id))
        if self.closing and self.close_after is not None and str(request_id) == str(self.close_after):
            self.close_now.set()


# The connection whose MCP session runs in this context. run_session sets it in the connection's own task
# before the session starts: every task of that session (its reader, the handler of each request)
# inherits it, and no other connection's task can see it. None anywhere else.
CONNECTION: contextvars.ContextVar[Bound | None] = contextvars.ContextVar("dmx_docs_connection", default=None)


MCP_SERVER_LOGGER = "mcp.server.mcpserver.server"


class _NoToolDetails(logging.Filter):
    """On the MCP library's server logger: drops its records about a failing tool ("Tool %r failed: %r",
    "Tool %r raised an unexpected exception" with the traceback), whose text can carry the call's
    arguments, and strips the traceback from its other records. World.call logs each call's outcome."""

    def filter(self, record: logging.LogRecord) -> bool:
        if str(record.msg).startswith("Tool "):
            return False
        record.exc_info, record.exc_text = None, None
        return True


def quiet_mcp_tool_logs() -> None:
    logger = logging.getLogger(MCP_SERVER_LOGGER)
    if not any(isinstance(f, _NoToolDetails) for f in logger.filters):
        logger.addFilter(_NoToolDetails())


class Busy(ToolError):
    """Every worker stayed taken for busy_seconds."""


class Gate:
    """The worker pool shared by every world: at most `workers` tool calls run at once, each in a worker
    thread (the tools are synchronous: on the event loop they would stop every other request). A call
    that waits longer than busy_seconds for a worker is refused as busy."""

    def __init__(self, workers: int, busy_seconds: float):
        self.workers = max(1, int(workers))
        self.busy_seconds = busy_seconds
        self._slots = anyio.CapacityLimiter(self.workers)    # held from the start to the end of a call
        self._threads = anyio.CapacityLimiter(self.workers)  # the threads running them (never waited on)

    async def run(self, fn):
        try:
            with anyio.fail_after(self.busy_seconds):
                await self._slots.acquire()
        except TimeoutError:
            raise Busy(BUSY) from None
        try:
            # Not abandoned when the request goes away: the slot is held until the thread is done.
            return await anyio.to_thread.run_sync(fn, limiter=self._threads)
        finally:
            self._slots.release()


def request_caller(ctx) -> Caller | None:
    """The caller of the pipe connection this tool call came in on (None: not on a connection, or the
    connection has no signed-in caller, or its new identification was refused). `ctx`, the call's MCP
    context, carries nothing about the caller: the caller belongs to the session's tasks (CONNECTION)."""
    bound = CONNECTION.get()
    caller = bound.conn.caller if bound is not None and not bound.closing else None
    return caller if isinstance(caller, Caller) else None


async def refresh_caller(ctx) -> bool:
    """Before a tool call: the connection is identified again when its identification is older than
    [central] caller_cache_seconds. False when that was refused: the call answers REFUSED and the
    connection closes once that answer is written. True otherwise (also outside a connection)."""
    bound = CONNECTION.get()
    if bound is None:
        return True
    if bound.closing:
        return False
    try:
        await bound.conn.refresh(bound.max_age)
    except Refused:
        try:
            request_id = ctx.request_context.request_id
        except (AttributeError, LookupError, ValueError):
            request_id = None   # unknown: the connection closes after the next frame
        bound.refuse(request_id)
        return False
    except BaseException:
        if bound.conn.refused and not bound.closing:   # refused, but this call was cancelled meanwhile:
            bound.refuse(None, answered=False)          # nothing will answer it, close at once
        raise
    return True


class World:
    """One world of the central server: its tools (built with NO_RIGHTS), the shared pool, and why it is
    not served (refusal: every tool call answers with it)."""

    def __init__(self, cfg: Config, gate: Gate | None = None, not_served: dict[str, str] | None = None,
                 refusal: str | None = None):
        self.cfg = cfg
        self.name = cfg.world or "docs"
        self.gate = gate or Gate(cfg.central_workers, cfg.central_busy_seconds)
        self.not_served = not_served if not_served is not None else {}  # world -> reason, every world's
        self.refusal = refusal
        self.paused = False   # the nightly update is replacing the world's files
        self.paused_at = 0.0  # monotonic time of the pause
        self.running = 0      # calls of this world past the checks, not yet finished (event loop only)
        self.warming = False  # the cache warmer is reading this world's files (its own thread)
        self.warmer: CacheWarmer | None = None
        self.tools = DocTools(cfg, NO_RIGHTS)

    def load_vectors(self) -> None:
        """Load the world's vectors now (start-up) rather than at its first search."""
        if not self.cfg.embeddings_enabled:
            return
        try:
            con = self.tools._con()
            try:
                self.tools.searcher.vectors.ensure(con)
            finally:
                con.close()
        except Exception as e:  # loaded at the first search instead
            log.warning("World %s: vectors not loaded at start: %s", self.name, type(e).__name__)

    async def pause(self, wait: float | None = None) -> int:
        """Stop answering: new calls are refused at once, the running ones get up to `wait` seconds
        (PAUSE_WAIT_SECONDS) to finish, then the vector files are released so the update can replace them.
        Returns how many calls were still running. No await between a call's check of `paused` and its
        count in `running`, so a call is either refused or waited for."""
        self.paused = True
        self.paused_at = time.monotonic()
        deadline = time.monotonic() + (PAUSE_WAIT_SECONDS if wait is None else wait)
        while self.running > 0 and time.monotonic() < deadline:
            await anyio.sleep(0.05)
        # The warmer stops within one block once it sees `paused`: its open files would block their replacement.
        warm_deadline = time.monotonic() + WARM_STOP_SECONDS
        while self.warming and time.monotonic() < warm_deadline:
            await anyio.sleep(0.05)
        await anyio.to_thread.run_sync(self.tools.searcher.vectors.release)
        log.info("World %s paused (%d calls still running)", self.name, self.running)
        return self.running

    async def resume(self) -> None:
        """Answer again, from the files the update put in place (vectors loaded now, as at start-up)."""
        if self.refusal is None:
            await anyio.to_thread.run_sync(self.load_vectors)
        self.paused = False
        if self.warmer is not None and self.refusal is None:
            self.warmer.add(self)   # the new files are not in the cache yet
        log.info("World %s resumed", self.name)

    def registrar(self, mcp):
        """mcp.tool, with each tool function wrapped by `wrap` before it is registered."""
        def tool(*args, **opts):
            register = mcp.tool(*args, **opts)
            return lambda fn: register(self.wrap(fn, opts.get("name") or fn.__name__))
        return tool

    def wrap(self, fn, name: str):
        """An async tool with fn's name, text, parameters and result type, plus a `ctx` parameter that MCP
        fills with the request context (left out of the tool's schema). `name`: the tool's name, for the log."""
        hints = typing.get_type_hints(fn)
        sig = inspect.signature(fn)
        params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in sig.parameters.values()]
        params.append(inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context))

        async def tool(ctx, **kwargs):
            return await self.call(name, fn, kwargs, ctx)

        tool.__name__, tool.__qualname__, tool.__doc__, tool.__module__ = (
            fn.__name__, fn.__qualname__, fn.__doc__, fn.__module__)
        tool.__signature__ = sig.replace(parameters=params,
                                         return_annotation=hints.get("return", sig.return_annotation))
        tool.__annotations__ = {**hints, "ctx": Context}
        return tool

    async def call(self, name: str, fn, kwargs: dict, ctx):
        started = time.monotonic()
        caller = request_caller(ctx)   # for the log line when the new identification is refused
        outcome = "error"
        try:
            if not await refresh_caller(ctx):
                outcome = "refused"
                raise ToolError(pipes.REFUSED)
            caller = request_caller(ctx)
            if caller is None:
                outcome = "not signed in"
                raise ToolError(NOT_SIGNED_IN)
            if self.refusal:
                outcome = "not served"
                raise ToolError(self.refusal)
            if self.paused and time.monotonic() - self.paused_at > MAX_PAUSE_SECONDS:
                log.warning("World %s was paused for more than %g h: reopened by itself", self.name,
                            MAX_PAUSE_SECONDS / 3600)
                await self.resume()
            if self.paused:
                outcome = "paused"
                raise ToolError(UPDATING)
            self.running += 1
            try:
                result = await self.gate.run(functools.partial(self._run, caller, fn, kwargs))
            except Busy:
                outcome = "busy"
                raise
            except Exception as e:  # the type only: the text can hold the arguments
                outcome = f"error {type(e).__name__}"
                raise
            finally:
                self.running -= 1
            if name == "index_status" and self.not_served and isinstance(result, str):
                result = result + "\n\n" + not_served_text(self.not_served)
            outcome = "ok"
            return result
        finally:
            log.info("%s %s %s %.2f s %s", self.name, name, caller.label if caller else "-",
                     time.monotonic() - started, outcome)

    def _run(self, caller: Caller, fn, kwargs: dict):
        """In the worker thread: the tool body, as the request's caller."""
        with self.tools.as_caller(caller):
            return fn(**kwargs)


def not_served_text(not_served: dict[str, str]) -> str:
    return "Worlds of this server not served now:\n" + "\n".join(
        f"- {world}: not served: {reason}" for world, reason in sorted(not_served.items()))


def free_memory_bytes() -> int | None:
    """Free physical memory (GlobalMemoryStatusEx); None when it cannot be read."""
    if os.name != "nt":
        return None

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return int(status.ullAvailPhys)


def vector_file_bytes(cfg: Config) -> int:
    """Size of the world's vector files for its current vector version (the .npy cache and the faiss
    index file); without a cache yet, the size of the float16 vectors and ids it will be made of."""
    if not cfg.embeddings_enabled or not cfg.db_path.exists():
        return 0
    from .search import VectorIndex

    try:
        with closing(store.connect(cfg.db_path, create=False)) as con:
            version = store.get_meta(con, "vec_version", "0")
            index = VectorIndex(cfg)
            ids_p, mat_p = index._cache_paths(version)
            if ids_p.exists() and mat_p.exists():
                return sum(p.stat().st_size for p in (ids_p, mat_p, index._ivf_path(version)) if p.exists())
            n = con.execute("SELECT count(*) FROM vectors").fetchone()[0]
            first = con.execute("SELECT vec FROM vectors LIMIT 1").fetchone()
    except (sqlite3.Error, OSError):
        return 0
    return n * ((len(first[0]) if first else 0) + 8)


def warm_files(cfg: Config) -> list[Path]:
    """The files a search of the world reads from disk, biggest first: its database (and WAL) and the
    vector caches (memory-mapped). The faiss index file is not one: faiss reads it into memory."""
    d = cfg.world_dir
    files = [cfg.db_path, cfg.db_path.with_name(cfg.db_path.name + "-wal"), *d.glob("vec_*.npy")]
    found = []
    for p in files:
        try:
            if p.is_file():
                found.append((p.stat().st_size, p))
        except OSError:
            pass
    return [p for _, p in sorted(found, key=lambda e: -e[0])]


class CacheWarmer:
    """Reads each world's files once, start to end, in its own thread, so that Windows keeps them in its file
    cache: searches then read memory instead of the disk. One world at a time, in the order given; a world is
    left (and its files closed) as soon as it is paused for its update, and taken again when it resumes."""

    def __init__(self, free_memory: Callable[[], int | None] = None):
        self._todo: queue.Queue = queue.Queue()
        self._free_memory = free_memory or free_memory_bytes
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None   # runs while there is work, then ends
        self._stopped = False

    def add(self, world: World) -> None:
        with self._lock:
            if self._stopped:
                return
            self._todo.put(world)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="dmx-cache-warmer", daemon=True)
                self._thread.start()

    def stop(self) -> None:
        """The server stops: the world being read is left at the next block, nothing more is read."""
        with self._lock:
            self._stopped = True

    def _run(self) -> None:
        while True:
            with self._lock:
                try:
                    world = None if self._stopped else self._todo.get_nowait()
                except queue.Empty:
                    world = None
                if world is None:
                    self._thread = None
                    return
            try:
                self.warm(world)
            except Exception as e:  # noqa: BLE001  (never stops the server)
                log.warning("World %s: cache warming failed: %s: %s", world.name, type(e).__name__, e)

    def warm(self, world: World) -> int:
        """Read the world's files; returns the bytes read. Stops when the world is paused."""
        world.warming = True   # set before `paused` is read: pause() waits for it
        try:
            return read_into_cache(world.name, world.cfg, lambda: world.paused or self._stopped,
                                   self._free_memory, "server stopping" if self._stopped else "paused for its update")
        finally:
            world.warming = False


def read_into_cache(name: str, cfg: Config, leave: Callable[[], bool] = lambda: False,
                    free_memory: Callable[[], int | None] = None, why: str = "") -> int:
    """Read the world's files (warm_files) start to end in big blocks, so that Windows keeps them in its file
    cache: on a disk that is fast for long reads and slow for scattered small ones (the VM's), the scattered
    reads of the opening and of searches then come from memory. Returns the bytes read; stops when leave()."""
    free_memory = free_memory or free_memory_bytes
    if leave():
        return 0
    started, total = time.monotonic(), 0
    for path in warm_files(cfg):
        size = path.stat().st_size
        free = free_memory()
        if free is not None and size + WARM_MARGIN_BYTES > free:
            log.info("World %s: %s not read into the file cache (%.1f GB, %.1f GB of memory free)",
                     name, path.name, size / GB, free / GB)
            continue
        with open(path, "rb", buffering=0) as f:
            while not leave():
                block = f.read(WARM_BLOCK_BYTES)
                if not block:
                    break
                total += len(block)
        if leave():
            log.info("World %s: cache warming stopped (%s)", name, why or "stopped")
            return total
    log.info("World %s: %.1f GB read into the file cache in %.0f s", name, total / GB, time.monotonic() - started)
    return total


def world_names(config_path: Path) -> list[str]:
    with open(config_path, "rb") as f:
        names = list((tomllib.load(f).get("worlds") or {}))
    if not names:
        raise ValueError(f"{config_path} has no [worlds.<name>] tables: serve-all serves worlds")
    return names


async def _start_admin(app, port: int):
    """The admin app on 127.0.0.1:port in this event loop. Returns the coroutine function that stops it.
    Raises RuntimeError when the port cannot be taken: without it no update could pause the worlds."""
    import asyncio

    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, proxy_headers=False,
                                           lifespan="off", log_level="warning"))
    server.install_signal_handlers = lambda: None   # the main server owns them
    async def serve():
        try:
            await server.serve()
        except SystemExit:   # uvicorn exits when it cannot bind; that must not end the loop
            pass

    task = asyncio.ensure_future(serve())
    for _ in range(100):
        if server.started or task.done():
            break
        await asyncio.sleep(0.05)
    if not server.started:
        task.cancel()
        raise RuntimeError(f"The admin listener could not start on 127.0.0.1:{port} (port taken?).")
    log.info("Admin listener on http://127.0.0.1:%d (pause/resume of a world)", port)

    async def stop():
        server.should_exit = True
        await task
    return stop


def _is_loopback(host: str | None) -> bool:
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def build_admin_app(served: dict[str, World]) -> Starlette:
    """POST /<world>/pause and /<world>/resume (paths /_admin/<world>/...; serve runs it on its own
    loopback listener): the nightly update of one world (dmx.ps1 pull). Refused with 403 unless the
    peer is this machine, the request carries X-DMX-Admin: 1 and has no Origin header (a web page in a
    browser on this machine cannot send it cross-origin)."""

    async def admin(request):
        if not request.client or not _is_loopback(request.client.host):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        if request.headers.get(ADMIN_HEADER) != "1" or "origin" in request.headers:
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        world = served.get(request.path_params["world"])
        if world is None:
            return JSONResponse({"error": "Unknown world"}, status_code=404)
        if request.url.path.endswith("/pause"):
            return JSONResponse({"paused": True, "running": await world.pause()})
        await world.resume()
        return JSONResponse({"paused": False})

    return Starlette(routes=[Route("/_admin/{world}/pause", admin, methods=["POST"]),
                             Route("/_admin/{world}/resume", admin, methods=["POST"])])


def build_worlds(config_path: Path, worlds: list[str] | None = None) -> tuple[dict[str, World], dict, Config]:
    """Every world of the config (or those named): its World (one worker pool for all of them) and its MCP
    server (build_server, central mode). Returns (World by name, MCP server by name, the first world's
    config: it holds the [central] and [access] settings). Raises ValueError, naming them, when a world
    does not have access = "acl". A world without enough free memory for its vectors is not served: each
    of its tool calls answers why."""
    config_path = Path(config_path)
    quiet_mcp_tool_logs()
    cfgs = [load_config(config_path, world=name) for name in (worlds or world_names(config_path))]
    refused = [cfg.world for cfg in cfgs if cfg.access != "acl"]
    if refused:
        raise ValueError(f"serve-all serves only worlds with access = \"acl\" (each person sees what the "
                         f"file server lets them read); not \"acl\": {', '.join(refused)}")
    if any(cfg.world == WHOAMI for cfg in cfgs):
        raise ValueError(f"serve-all cannot serve a world named {WHOAMI}: that pipe answers who is signed in")
    first = cfgs[0]
    gate = Gate(first.central_workers, first.central_busy_seconds)
    not_served: dict[str, str] = {}
    served, servers = {}, {}
    from .server import build_server

    for cfg in cfgs:
        if first.central_warm_cache:
            # Before the opening: right after a reboot the opening's own queries are scattered reads, which
            # take hours on the VM's disk; one long read of the files takes about a minute per 10 GB.
            try:
                read_into_cache(cfg.world, cfg)
            except OSError as e:
                log.warning("World %s: not read into the file cache: %s", cfg.world, e)
        sources.refresh(cfg)  # root/excluded folders are managed on the configuration page
        need, free = vector_file_bytes(cfg) + GB, free_memory_bytes()
        refusal = None
        if free is not None and need > free:
            not_served[cfg.world] = NO_MEMORY
            refusal = f"{cfg.world}: not served: {NO_MEMORY} on the server."
            log.warning("World %s not served: not enough memory (vectors and 1 GB margin %.1f GB, free %.1f GB)",
                        cfg.world, need / GB, free / GB)
        world = World(cfg, gate, not_served, refusal)
        if refusal is None:
            world.load_vectors()
        servers[cfg.world] = build_server(cfg, central=True, world=world)
        served[cfg.world] = world
    return served, servers, first


async def run_session(mcp, conn: Connection, max_age: float = 300) -> None:
    """One MCP session of a world's server over a pipe connection, as over stdio: one JSON message per
    line each way. The connection is bound to the session's tasks first (CONNECTION); a tool call
    identifies it again when its identification is max_age seconds old ([central] caller_cache_seconds).
    Ends when the client closes the pipe, the pipe breaks, or a new identification was refused (once
    that call's answer is written; at once when the client cancelled that call; at the latest
    REFUSED_CLOSE_SECONDS after the refusal)."""
    import mcp_types as types
    from mcp.shared.message import SessionMessage

    # This task is the connection's own (serve_pipe starts one per connection): the session's tasks are
    # all started below it and inherit the value; no other connection sees it.
    bound = Bound(conn, max_age)
    CONNECTION.set(bound)
    lowlevel = mcp._lowlevel_server
    read_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, write_reader = anyio.create_memory_object_stream[SessionMessage](0)
    reading = anyio.CancelScope()
    watching = anyio.CancelScope()   # the closer's
    written = anyio.Event()

    async def reader():
        with reading:
            await read_lines()

    async def read_lines():
        async with read_writer:
            while (line := await conn.receive_line()) is not None:
                if not line.strip():
                    continue
                try:
                    message = types.jsonrpc_message_adapter.validate_json(line, by_name=False)
                except Exception:  # handed to the session, as stdio does; without the line (MCP logs it)
                    await read_writer.send(ValueError("a line that is not a JSON-RPC message"))
                    continue
                params = getattr(message, "params", None)
                if (getattr(message, "method", None) == "notifications/cancelled"
                        and getattr(message, "id", None) is None and isinstance(params, dict)
                        and params.get("requestId") is not None):
                    bound.client_cancelled(params["requestId"])
                await read_writer.send(SessionMessage(message))

    async def writer(scope: anyio.CancelScope):
        try:
            async with write_reader:
                async for session_message in write_reader:
                    message = session_message.message
                    await conn.send_line(message.model_dump_json(by_alias=True, exclude_unset=True))
                    if bound.closing and (bound.close_after is None
                                          or getattr(message, "id", None) == bound.close_after):
                        scope.cancel()   # the REFUSED answer is written: the connection closes
                        return
        except anyio.BrokenResourceError:   # the client is gone: nobody to answer, the session ends
            scope.cancel()
        finally:
            written.set()

    async def closer(scope: anyio.CancelScope):
        """Once a new sign-in was refused: the connection closes at once when the REFUSED answer will never
        be written (the client cancelled that request), else at the latest REFUSED_CLOSE_SECONDS later
        (normally the writer closes it as soon as that answer is written)."""
        with watching:
            await bound.refused.wait()
            with anyio.move_on_after(REFUSED_CLOSE_SECONDS):
                await bound.close_now.wait()
            scope.cancel()

    async with anyio.create_task_group() as tg:
        tg.start_soon(reader)
        tg.start_soon(writer, tg.cancel_scope)
        tg.start_soon(closer, tg.cancel_scope)
        await lowlevel.run(read_stream, write_stream, lowlevel.create_initialization_options())
        # The session is over and closed its write stream: the writer sends what is left, then the
        # reader (which may still wait for a line) and the closer are cancelled.
        with anyio.move_on_after(30):
            await written.wait()
        reading.cancel()
        watching.cancel()


def whoami_answer(caller: Caller | None, not_served: dict[str, str]) -> str:
    """The whoami pipe's one line."""
    if not isinstance(caller, Caller):
        return json.dumps({"error": NOT_SIGNED_IN})
    return json.dumps({"caller": caller.label, "admin": caller.admin, "groups": len(caller.sids),
                       "not_served": dict(not_served)})


async def serve(config_path: Path, worlds: list[str] | None = None, *,
                identify: Callable[[int], Caller] | None = None, pipe_prefix: str = "dmx-docs-",
                task_status=anyio.TASK_STATUS_IGNORED) -> None:
    """The central server, until cancelled: every world of the config (or those named) on the pipe
    <pipe_prefix><world>, one MCP session per connection; <pipe_prefix>whoami answers one JSON line about
    its caller, then closes; the admin listener (pause/resume) on 127.0.0.1:[central] admin_port.
    identify(pipe handle) -> Caller signs each connection in (default: the client's Windows token, under
    the sign-in policy of signin.py). task_status.started() once every pipe exists. Raises ValueError (a
    world without access = "acl") or RuntimeError (the admin port or a pipe name taken) before serving.
    All pipes run in one task group: an error of any pipe after start stops every world (the scheduled
    task restarts the server)."""
    served, servers, first = build_worlds(config_path, worlds)
    if identify is None:
        identify = pipes.token_identify(first.access_admins, allowed_domain(first.access_domain_sid),
                                        CallerCache(first.central_caller_cache_seconds))
    not_served = next(iter(served.values())).not_served   # shared by every world
    limits = {"max_connections": first.central_max_connections,
              "first_line_seconds": first.central_first_line_seconds}

    async def whoami(conn: Connection) -> None:
        await conn.send_line(whoami_answer(conn.caller, not_served))

    stop_admin = await _start_admin(build_admin_app(served), first.central_admin_port)
    warmer = CacheWarmer() if first.central_warm_cache else None
    try:
        if warmer is not None:   # read already by build_worlds; again after each world's update (resume)
            for world in served.values():
                if world.refusal is None:
                    world.warmer = warmer
        async with anyio.create_task_group() as tg:
            for name, mcp in servers.items():
                await tg.start(functools.partial(serve_pipe, pipe_prefix + name,
                                                 functools.partial(run_session, mcp,
                                                                   max_age=first.central_caller_cache_seconds),
                                                 identify, **limits))
            await tg.start(functools.partial(serve_pipe, pipe_prefix + WHOAMI, whoami, identify, **limits))
            log.info("Serving %s on the pipes %s<world> (%d workers, busy after %g s, at most %d connections "
                     "per world)%s", ", ".join(servers), pipe_prefix, first.central_workers,
                     first.central_busy_seconds, first.central_max_connections,
                     f"; not served: {', '.join(not_served)}" if not_served else "")
            task_status.started()
    except BaseExceptionGroup as group:   # one pipe failed (its name taken): that error, not a group
        if len(group.exceptions) == 1 and isinstance(group.exceptions[0], Exception):
            raise group.exceptions[0] from None
        raise
    finally:
        if warmer is not None:
            warmer.stop()
        with anyio.CancelScope(shield=True):
            await stop_admin()
