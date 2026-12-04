"""Configuration loading (TOML)."""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("dmx_docs.config")

DEFAULT_EXCLUDES = ["~$*", ".*", "$RECYCLE.BIN", "System Volume Information"]
WORLD_NAME = re.compile(r"[a-z0-9_-]+")
# Facet rules, MCP tools and server instructions of a world (see facets.py and server.py).
PROFILES = ("projects", "marketing", "documentation", "offers", "engineering", "service", "none")


# [central] keys of the former HTTP listener, ignored with one warning per config file.
OLD_CENTRAL_KEYS = ("port", "certfile", "keyfile")
_warned: set[tuple[str, tuple[str, ...]]] = set()


def _default_workers() -> int:
    # Extraction is mostly CPU work (sorted PDF text); one core is left for the main process.
    return max(1, min(16, (os.cpu_count() or 2) - 1))


@dataclass
class Config:
    # Root folders and excluded folders are managed on the configuration page
    # (stored in the index database, see sources.py); `roots` in config.toml
    # only seeds them on first use.
    roots: list[str]
    data_dir: Path
    excluded_dirs: list[str] = field(default_factory=list)
    extensions: list[str] = field(default_factory=lambda: [".pdf", ".docx", ".doc"])
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    max_file_mb: float = 300
    max_pdf_pages: int = 3000
    max_sheet_rows: int = 5000
    max_sheet_columns: int = 200
    workers: int = field(default_factory=_default_workers)
    doc_converter: str = "auto"
    libreoffice_path: str | None = None

    embeddings_enabled: bool = True
    embedding_model: str = "intfloat/multilingual-e5-large"
    query_prefix: str = "query: "
    passage_prefix: str = "passage: "
    embed_batch_size: int = 1
    embed_gpu_batch_size: int = 64
    embed_threads: int | None = None
    embed_device: str = "auto"  # 'auto' (GPU if available), 'cpu' or 'cuda'

    max_read_chars: int = 40000
    thesaurus_path: str | None = None   # thesaurus.toml next to config.toml by default
    expand_synonyms: bool = False       # expand keyword searches with the thesaurus
    ivf_min_rows: int = 200_000         # worlds with at least this many vectors use a faiss IVF index
    ivf_lists: int = 2048               # IVF cells
    ivf_nprobe: int = 64                # IVF cells searched per query
    register_path: str | None = None    # register.csv (installed machines) next to config.toml by default
    corrections_path: str | None = None  # corrections.csv (offers world: the user's own statuses and amounts)
    verified_dir: str | None = None     # offers world: the shared folder of verified offer records (verified.py)
    verified_mirror: str | None = None  # offers world: the pull's local copy of it, read when the share is unreachable
    verify_per_request: int = 15        # offers world: revisions listed under "To verify" per answer
    map_path: str | None = None         # world map text (maps\<world>.md next to config.toml), see worldmap.py
    knowledge_path: str | None = None   # knowledge cards (knowledge\ next to config.toml), see knowledge.py
    export_dir: str | None = None  # where export_image saves files (default: ~\Claude\dmx-images)
    config_path: Path | None = None
    # A world is one family of documents with its own index (projects, marketing...), chosen
    # with --world. None: a config without [worlds] tables, one index directly in data_dir.
    world: str | None = None
    world_title: str | None = None
    profile: str = "projects"
    disciplines_path: str | None = None  # engineering world: the discipline rules (disciplines.toml), see disciplines.py
    # OCR of PDF pages without text (ocr.py). The language files live in tessdata_dir.
    ocr_enabled: bool = True
    ocr_languages: str = "fra"
    ocr_dpi: int = 300
    ocr_tessdata: str | None = None
    # Picture descriptions by a local vision model (describe.py, vision.py).
    vision_enabled: bool = True
    vision_url: str = "http://127.0.0.1:11434"   # the Ollama on this machine: pictures are sent only there
    vision_model: str = "gemma4:12b"
    vision_timeout_s: float = 180
    vision_min_side: int = 150                   # smaller pictures (icons, bullets) are not described
    vision_pdf_picture_share: float = 0.15       # a PDF page with text is described when pictures cover this share
    vision_parallel_requests: int = 1
    # Per-person access (access.py): "world" = every caller reads everything, "acl" = each caller sees
    # the documents whose folder's file-server reading rule lets them read.
    access: str = "world"
    access_admins: list[str] = field(default_factory=list)   # accounts that see every document
    access_domain_sid: str | None = None                      # AD domain SID prefix (else the running account's)
    # The central server (serve-all, central.py): every world on a named pipe. [central] in config.toml.
    central_admin_port: int = 8766            # pause/resume of a world for its update: 127.0.0.1 only, plain HTTP
    central_workers: int = 4                  # tool calls running at once, all worlds together
    central_busy_seconds: float = 30          # a call waiting longer for a worker gets "busy"
    central_caller_cache_seconds: float = 300  # signed-in callers and their per-world Access kept this long
    central_max_connections: int = 50         # open connections per world; one more finds the server busy
    central_first_line_seconds: float = 30    # a connection that sends nothing this long is closed
    central_warm_cache: bool = True           # read each world's database once at start: searches then hit RAM

    def __post_init__(self) -> None:
        self.extensions = [e.lower() if e.startswith(".") else "." + e.lower() for e in self.extensions]
        self.set_sources(self.roots, self.excluded_dirs, self.exclude)

    def set_sources(self, roots: list[str], excluded_dirs: list[str], patterns: list[str]) -> None:
        from .store import path_key

        self.roots = list(roots)
        self.excluded_dirs = list(excluded_dirs)
        self.exclude = list(patterns)
        self.root_keys = [path_key(r) for r in self.roots]
        self.excluded_keys = {path_key(d) for d in self.excluded_dirs}
        self._name_patterns = [p.lower() for p in self.exclude if "/" not in p]
        self._path_patterns = [p.lower() for p in self.exclude if "/" in p]

    def is_excluded_dir(self, key: str) -> bool:
        """True if the folder (path_key) or one of its parents is excluded."""
        if not self.excluded_keys:
            return False
        from .store import is_under

        return any(is_under(key, ex) for ex in self.excluded_keys)

    def allows(self, key: str) -> bool:
        """True if a path (path_key) is inside a root and not in an excluded folder."""
        from .store import is_under

        return any(is_under(key, rk) for rk in self.root_keys) and not self.is_excluded_dir(key)

    @property
    def world_dir(self) -> Path:
        """Local folder of this world's index, search cache and logs."""
        return self.data_dir / self.world if self.world else self.data_dir

    @property
    def db_path(self) -> Path:
        return self.world_dir / "index.sqlite3"

    @property
    def access_path(self) -> Path:
        return self.world_dir / "access.sqlite3"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"  # one embedding model for every world

    @property
    def logs_dir(self) -> Path:
        return self.world_dir / "logs"

    @property
    def tessdata_dir(self) -> Path:
        """Tesseract language files: [ocr] tessdata, else next to data_dir (C:\\dmx-rag\\tessdata)."""
        return Path(self.ocr_tessdata) if self.ocr_tessdata else self.data_dir.parent / "tessdata"

    @property
    def server_name(self) -> str:
        """MCP server name in Claude Desktop: dmx-<world> (dmx-projects, dmx-marketing...); dmx-docs for
        a config without worlds."""
        return f"dmx-{self.world}" if self.world else "dmx-docs"

    def is_excluded(self, name: str, path: str) -> bool:
        name_l = name.lower()
        if any(fnmatch.fnmatchcase(name_l, p) for p in self._name_patterns):
            return True
        if self._path_patterns:
            path_l = path.replace("\\", "/").lower()
            return any(fnmatch.fnmatchcase(path_l, p) for p in self._path_patterns)
        return False

    def extract_options(self) -> dict:
        """Plain-dict options passed to extraction worker processes."""
        return {
            "max_pdf_pages": self.max_pdf_pages,
            "max_sheet_rows": self.max_sheet_rows,
            "max_sheet_columns": self.max_sheet_columns,
            "doc_converter": self.doc_converter,
            "libreoffice_path": self.libreoffice_path,
        }


def load_config(path: str | os.PathLike, world: str | None = None) -> Config:
    """Read config.toml. When it has [worlds.<name>] tables, one world is used: `world`, else
    $DMX_DOCS_WORLD, else 'projects'. A world table may set title, profile, extensions, exclude,
    roots (first-run seed), register, ocr and vision; all other settings are shared by every world."""
    path = Path(path)
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    idx = dict(raw.get("index", {}))
    emb = raw.get("embeddings", {})
    srv = raw.get("server", {})
    worlds = raw.get("worlds") or {}

    name = world or os.environ.get("DMX_DOCS_WORLD") or None
    if worlds:
        name = name or ("projects" if "projects" in worlds else None)
        if name not in worlds:
            raise ValueError(f"Unknown world '{name or ''}'. Configured worlds in {path}: {', '.join(worlds)}")
        if not WORLD_NAME.fullmatch(name):
            raise ValueError(f"World names use lowercase letters, digits, '-' and '_' only: '{name}'")
    elif name:
        raise ValueError(f"{path} has no [worlds.<name>] tables: --world {name} cannot be used")
    w = worlds.get(name, {}) if name else {}
    for key in ("roots", "extensions", "exclude"):
        if key in w:
            idx[key] = w[key]

    if name and w.get("profile") == "engineering" and "groups" in w:
        raise ValueError(f"World '{name}': groups are no longer used; write the folders in roots")

    roots = idx.get("roots") or []
    # DMX_DOCS_DATA_DIR: a machine whose working copies are not where the shared config says (the VM:
    # its C: is full, its data disk is J:). dmx.ps1 sets it from DMX_RAG_LOCAL for every command it runs.
    data_dir = Path(os.environ.get("DMX_DOCS_DATA_DIR") or idx.get("data_dir", "data"))
    if not data_dir.is_absolute():
        data_dir = (path.parent / data_dir).resolve()

    kwargs: dict = {"roots": [str(r) for r in roots], "data_dir": data_dir, "config_path": path.resolve()}
    if name:
        profile = w.get("profile", "none")
        if profile not in PROFILES:
            raise ValueError(f"World '{name}': unknown profile '{profile}' (use {', '.join(PROFILES)})")
        kwargs.update(world=name, world_title=w.get("title") or name.capitalize(), profile=profile)
    for key in ("extensions", "exclude", "max_file_mb", "max_pdf_pages", "max_sheet_rows", "max_sheet_columns",
                "workers",
                "doc_converter", "libreoffice_path"):
        if key in idx:
            kwargs[key] = idx[key]
    mapping = {
        "enabled": "embeddings_enabled",
        "model": "embedding_model",
        "query_prefix": "query_prefix",
        "passage_prefix": "passage_prefix",
        "batch_size": "embed_batch_size",
        "gpu_batch_size": "embed_gpu_batch_size",
        "threads": "embed_threads",
        "device": "embed_device",
    }
    for key, attr in mapping.items():
        if key in emb:
            kwargs[attr] = emb[key]
    if "max_read_chars" in srv:
        kwargs["max_read_chars"] = srv["max_read_chars"]
    srch = raw.get("search", {})
    thesaurus = srch.get("thesaurus", "thesaurus.toml")
    if thesaurus:
        tp = Path(os.path.expandvars(str(thesaurus)))
        kwargs["thesaurus_path"] = str(tp if tp.is_absolute() else (path.parent / tp))
    kwargs["expand_synonyms"] = bool(srch.get("expand", False))
    for key in ("ivf_min_rows", "ivf_lists", "ivf_nprobe"):
        if key in srch:
            kwargs[key] = int(srch[key])
    # The world map (world_map tool): maps\<world>.md next to config.toml, or [worlds.<name>] map.
    mp = Path(os.path.expandvars(str(w.get("map") or f"maps/{name or 'default'}.md")))
    kwargs["map_path"] = str(mp if mp.is_absolute() else (path.parent / mp))
    # The knowledge cards (project_card, catalog): knowledge\ next to config.toml, or [worlds.<name>] knowledge.
    kp = Path(os.path.expandvars(str(w.get("knowledge") or "knowledge")))
    kwargs["knowledge_path"] = str(kp if kp.is_absolute() else (path.parent / kp))
    if name and kwargs["profile"] == "engineering":  # the discipline rules: disciplines.toml next to config.toml
        dp = Path(os.path.expandvars(str(w.get("disciplines") or "disciplines.toml")))
        kwargs["disciplines_path"] = str(dp if dp.is_absolute() else (path.parent / dp))
    if name:  # the machine register belongs to a world: data_dir\<world>\register.csv
        register = w.get("register", "register.csv" if kwargs["profile"] == "projects" else None)
        if register:
            rp = Path(os.path.expandvars(str(register)))
            kwargs["register_path"] = str(rp if rp.is_absolute() else data_dir / name / rp)
        if kwargs["profile"] == "offers":  # the user's corrections to the offer register, kept with the index
            corrections = w.get("corrections", "corrections.csv")
            if corrections:
                cp = Path(os.path.expandvars(str(corrections)))
                kwargs["corrections_path"] = str(cp if cp.is_absolute() else data_dir / name / cp)
            kwargs["verified_mirror"] = str(data_dir / name / "verified")
            if w.get("verified"):  # the shared folder of verified records; relative = next to config.toml
                vp = Path(os.path.expandvars(str(w["verified"])))
                kwargs["verified_dir"] = str(vp if vp.is_absolute() else path.parent / vp)
            if "verify_per_request" in w:
                kwargs["verify_per_request"] = int(w["verify_per_request"])
    else:
        register = srch.get("register", "register.csv")
        if register:
            rp = Path(os.path.expandvars(str(register)))
            kwargs["register_path"] = str(rp if rp.is_absolute() else (path.parent / rp))
    if srv.get("export_dir"):
        kwargs["export_dir"] = os.path.expandvars(os.path.expanduser(str(srv["export_dir"])))
    ocr = raw.get("ocr", {})
    for key, attr in (("enabled", "ocr_enabled"), ("languages", "ocr_languages"),
                      ("dpi", "ocr_dpi"), ("tessdata", "ocr_tessdata")):
        if key in ocr:
            kwargs[attr] = ocr[key]
    if name and "ocr" in w:  # a world can switch OCR off
        kwargs["ocr_enabled"] = bool(w["ocr"])
    vis = raw.get("vision", {})
    for key, attr in (("enabled", "vision_enabled"), ("url", "vision_url"), ("model", "vision_model"),
                      ("timeout_s", "vision_timeout_s"), ("min_side", "vision_min_side"),
                      ("pdf_picture_share", "vision_pdf_picture_share"),
                      ("parallel_requests", "vision_parallel_requests")):
        if key in vis:
            kwargs[attr] = vis[key]
    if name and "vision" in w:  # a world can switch picture descriptions off
        kwargs["vision_enabled"] = bool(w["vision"])
    acc = raw.get("access", {})
    if acc.get("admins"):
        kwargs["access_admins"] = [str(a) for a in acc["admins"]]
    if acc.get("domain_sid"):
        kwargs["access_domain_sid"] = str(acc["domain_sid"])
    if name and "access" in w:
        if w["access"] not in ("world", "acl"):
            raise ValueError(f"World '{name}': unknown access '{w['access']}' (use \"world\" or \"acl\")")
        kwargs["access"] = w["access"]
    cen = raw.get("central", {})
    for key, attr, kind in (("admin_port", "central_admin_port", int), ("workers", "central_workers", int),
                            ("busy_seconds", "central_busy_seconds", float),
                            ("caller_cache_seconds", "central_caller_cache_seconds", float),
                            ("max_connections", "central_max_connections", int),
                            ("first_line_seconds", "central_first_line_seconds", float)):
        if key in cen:
            kwargs[attr] = kind(cen[key])
    if "warm_cache" in cen:
        if not isinstance(cen["warm_cache"], bool):
            raise ValueError(f"{path}: [central] warm_cache must be true or false")
        kwargs["central_warm_cache"] = cen["warm_cache"]
    old = [key for key in OLD_CENTRAL_KEYS if key in cen]
    if old and (str(path), tuple(old)) not in _warned:
        _warned.add((str(path), tuple(old)))
        log.warning("%s: [central] %s no longer used (the central server serves named pipes): ignored.",
                    path, ", ".join(old))
    return Config(**kwargs)
