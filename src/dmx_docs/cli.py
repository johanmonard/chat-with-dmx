"""Command line: dmx-docs web | index | ocr | describe | embed | offers | verify-seed | status | search | read | serve | serve-all | acl-survey | permissions."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from .config import load_config


def _setup_logging(cfg, name: str) -> None:
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(cfg.logs_dir / f"{name}-{time.strftime('%Y%m%d')}.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)


def _relabel_engineering(cfg) -> None:
    """OCR and picture descriptions add text to documents: the engineering disciplines follow."""
    if cfg.profile != "engineering":
        return
    from .disciplines import RulesError
    from .indexer import refresh_disciplines
    try:
        refresh_disciplines(cfg)
    except RulesError as e:
        print(f"Disciplines not updated: {e}")
        sys.exit(2)


def _as_groups(p) -> None:
    p.add_argument("--as-groups", metavar="G1,G2",
                   help="act as members of these AD groups (admins only; worlds with access = \"acl\")")


def _caller(args, cfg, parser):
    """The caller for --as-groups (None: the process's own identity)."""
    groups = getattr(args, "as_groups", None)
    if not groups:
        return None
    from .access import Caller
    if not Caller.from_token(cfg.access_admins).admin:
        parser.error("--as-groups is for the admins listed in [access] admins.")
    try:
        return Caller.from_groups([g.strip() for g in groups.split(",") if g.strip()])
    except ValueError as e:
        parser.error(str(e))


def _leaves(e: BaseException) -> list[BaseException]:
    """The exceptions inside (nested) exception groups."""
    if isinstance(e, BaseExceptionGroup):
        return [leaf for sub in e.exceptions for leaf in _leaves(sub)]
    return [e]


def _serve_all(args, config_path: Path, parser) -> None:
    """The central server: every world on its named pipe, until stopped."""
    import functools

    import anyio

    from . import central
    worlds = [w.strip() for w in args.worlds.split(",") if w.strip()] if args.worlds else None
    # Before the first load_config: its warnings (old [central] keys) get the server's log format.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        load_config(config_path, world=(worlds or central.world_names(config_path))[0])
    except ValueError as e:
        parser.error(str(e))
    try:
        anyio.run(functools.partial(central.serve, config_path, worlds))
    except* (ValueError, RuntimeError) as group:   # a world without acl, the admin port or a pipe taken
        print("serve-all stopped: " + "; ".join(str(e) for e in _leaves(group)), file=sys.stderr)
        sys.exit(2)


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(prog="dmx-docs", description=__doc__)
    parser.add_argument("--config", default=os.environ.get("DMX_DOCS_CONFIG", "config.toml"),
                        help="path to config.toml (default: ./config.toml or $DMX_DOCS_CONFIG)")
    parser.add_argument("--world", default=None,
                        help="world (family of documents) to use, e.g. projects or marketing "
                             "(default: $DMX_DOCS_WORLD, else projects)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("web", help="open the configuration page (folders, scans, status)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1",
                   help="network interface (default: this computer only)")
    p.add_argument("--no-browser", action="store_true", help="don't open the browser")

    p = sub.add_parser("index", help="crawl the root folders and update the index")
    p.add_argument("--retry-errors", action="store_true", help="re-process files that failed before")

    p = sub.add_parser("embed", help="compute embeddings for chunks that have none yet")
    p.add_argument("--max-minutes", type=float, help="stop after this many minutes (resume later)")
    p.add_argument("--reset", action="store_true", help="drop all embeddings and start over")

    p = sub.add_parser("ocr", help="read the text of scanned PDF pages (OCR); run before embed")
    p.add_argument("--max-minutes", type=float, help="stop after this many minutes (resume later)")
    p.add_argument("--retry", action="store_true", help="read again the pages that failed or timed out")

    p = sub.add_parser("describe", help="describe pictures with the local vision model (Ollama); run before embed")
    p.add_argument("--max-minutes", type=float, help="stop after this many minutes (resume later)")
    p.add_argument("--retry", action="store_true", help="describe again the pictures that failed or timed out")
    p.add_argument("--shard", metavar="K/N", help="only part K of N of the documents (by id), to share the work "
                                                  "between N machines, each on its own copy of the index")
    p.add_argument("--import", dest="import_from", metavar="INDEX", action="append",
                   help="copy the picture descriptions of another copy of this world's index (made with --shard "
                        "on another machine) into this one, then stop; the next describe reuses them")
    p.add_argument("--compare", metavar="MODELS",
                   help="comma-separated Ollama models: describe a sample with each and write a side-by-side "
                        "HTML page (the index is not changed)")
    p.add_argument("--sample", type=int, default=25, help="pictures in the --compare sample (default 25)")
    p.add_argument("--out", help="folder for the --compare page (default: the world's logs folder)")

    p = sub.add_parser("offers", help="rebuild the offer register (offers world): revisions, priced lines, dates")
    p.add_argument("--review", action="store_true", help="also write the review list (review.csv)")
    p.add_argument("--projects-db", metavar="PATH",
                   help="projects index used for won / not won (default: the config's projects world)")
    p.add_argument("--max-minutes", type=float,
                   help="stop asking the model after this many minutes (the register is still written; run again)")

    p = sub.add_parser("verify-seed", help="store the fully right offers of earlier spot checks as verified "
                                           "records (offers world)")
    p.add_argument("folders", nargs="+", metavar="FOLDER", help="folders holding batch<n>.json / result<n>.json")
    p.add_argument("--dry-run", action="store_true", help="say what would be seeded, write nothing")

    p = sub.add_parser("status", help="show index statistics")
    _as_groups(p)
    sub.add_parser("map", help="print the world map (map file + live overview), as the world_map tool returns it")
    p = sub.add_parser("knowledge", help="check the knowledge cards (knowledge\\ next to config.toml)")
    p.add_argument("action", choices=["check"])

    p = sub.add_parser("search", help="try a search from the command line")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--mode", default="hybrid", choices=["hybrid", "keyword", "semantic"])
    p.add_argument("--folder")
    _as_groups(p)

    p = sub.add_parser("read", help="print a document as the read_document tool returns it")
    p.add_argument("path")
    p.add_argument("--start-page", type=int, default=1)
    p.add_argument("--end-page", type=int)
    _as_groups(p)

    p = sub.add_parser("serve", help="run the MCP server (stdio) for Claude Desktop / Claude Code")
    _as_groups(p)
    p = sub.add_parser("serve-all", help="run the central server: every world on a named pipe "
                                         "(\\\\<machine>\\pipe\\dmx-docs-<world>), each person answered "
                                         "with their own rights")
    p.add_argument("--worlds", default=None, metavar="A,B", help="worlds to serve (default: every world)")
    p = sub.add_parser("acl-survey", help="read-only: which accounts and groups can read the indexed folders "
                                          "(one report per world, changes nothing)")
    p.add_argument("--out", default=None, help="report folder (default: <world folder>/acl-survey)")
    p.add_argument("--files", action="store_true", help="also check every document for permissions of its own (slower)")
    p.add_argument("--workers", type=int, default=16)
    p = sub.add_parser("permissions", help="refresh access.sqlite3: the reading rule of every indexed folder "
                                           "(worlds with access = \"acl\"; changes no index)")
    p.add_argument("--out", action="append", default=None, metavar="PATH",
                   help="access.sqlite3 to write, master first (repeatable; default: the local world folder)")
    p.add_argument("--report-dir", default=None, help="folder for the change report (default: <world folder>/acl-survey)")
    p.add_argument("--workers", type=int, default=16)

    args = parser.parse_args(argv)
    config_path = Path(args.config)
    if not config_path.exists():
        parser.error(f"config file not found: {config_path.resolve()} "
                     "(copy config.example.toml to config.toml and edit it)")
    if args.command == "serve-all":  # every world: no --world
        _serve_all(args, config_path, parser)
        return
    try:
        cfg = load_config(config_path, world=args.world)
    except ValueError as e:
        parser.error(str(e))
    from .sources import refresh
    refresh(cfg)  # root/excluded folders are managed on the configuration page

    if args.command == "web":
        from .web import run_web
        run_web(cfg, host=args.host, port=args.port, open_browser=not args.no_browser)
        return

    if args.command == "serve":
        from .server import serve
        serve(cfg, _caller(args, cfg, parser))
        return

    if args.command == "index":
        from .disciplines import RulesError
        from .indexer import run_index
        _setup_logging(cfg, "index")
        print(f"Indexing {', '.join(cfg.roots)} -> {cfg.db_path} ({cfg.workers} workers)")
        started = time.monotonic()
        try:
            stats = run_index(cfg, retry_errors=args.retry_errors)
        except KeyboardInterrupt:
            print("Stopped. Run `dmx-docs index` again to continue.")
            sys.exit(130)
        except RulesError as e:
            print(f"Not indexed: {e}")
            sys.exit(2)
        print(f"Done in {(time.monotonic() - started) / 60:.1f} min: {stats.summary()}")
        print(f"Details (errors, skipped files): {cfg.logs_dir}")
        if cfg.embeddings_enabled:
            print("Next: `dmx-docs embed` to enable semantic search for new content.")
    elif args.command == "embed":
        from .embeddings import run_embed
        _setup_logging(cfg, "embed")
        try:
            run_embed(cfg, max_minutes=args.max_minutes, reset=args.reset)
        except KeyboardInterrupt:
            print("Stopped. Run `dmx-docs embed` again to continue.")
            sys.exit(130)
    elif args.command == "ocr":
        from .ocr import run_ocr
        _setup_logging(cfg, "ocr")
        try:
            run_ocr(cfg, max_minutes=args.max_minutes, retry=args.retry)
        except KeyboardInterrupt:
            print("Stopped. Run `dmx-docs ocr` again to continue.")
            sys.exit(130)
        _relabel_engineering(cfg)
    elif args.command == "describe":
        if args.compare:
            from .describe import run_compare
            run_compare(cfg, [m.strip() for m in args.compare.split(",") if m.strip()], sample=args.sample,
                        out_dir=args.out)
            return
        from .describe import import_descriptions, parse_shard, run_describe
        if args.import_from:
            from . import store
            con = store.connect(cfg.db_path)
            try:
                for other in args.import_from:
                    print(f"{import_descriptions(con, cfg, other)} picture descriptions imported from {other}")
            finally:
                con.close()
            return
        try:
            shard = parse_shard(args.shard)
        except ValueError as e:
            parser.error(str(e))
        _setup_logging(cfg, "describe")
        try:
            run_describe(cfg, max_minutes=args.max_minutes, retry=args.retry, shard=shard)
        except KeyboardInterrupt:
            print("Stopped. Run `dmx-docs describe` again to continue.")
            sys.exit(130)
        _relabel_engineering(cfg)
    elif args.command == "offers":
        if cfg.profile != "offers":
            print("Not an offers world: nothing to do.")
            return
        from .offers import run_offers
        _setup_logging(cfg, "offers")
        projects_db = args.projects_db
        if projects_db is None:
            try:
                projects_db = str(load_config(cfg.config_path, world="projects").db_path)
            except ValueError:  # no projects world in this config
                projects_db = None
        started = time.monotonic()
        try:
            stats = run_offers(cfg, projects_db=projects_db, review=args.review, max_minutes=args.max_minutes)
        except KeyboardInterrupt:
            print("Stopped. Run `dmx-docs offers` again (the model answers read so far are kept).")
            sys.exit(130)
        print(f"Done in {(time.monotonic() - started) / 60:.1f} min: {stats.summary()}")
    elif args.command == "verify-seed":
        if cfg.profile != "offers" or not cfg.verified_dir:
            print("Needs an offers world with `verified` set in [worlds.offers]: nothing to do.")
            sys.exit(1)
        from . import verified
        from .tools import DocTools
        con = DocTools(cfg)._con()
        try:
            for line in verified.seed_from_spot_checks(con, cfg, args.folders, dry_run=args.dry_run):
                print(line)
        finally:
            con.close()
    elif args.command == "acl-survey":
        from .aclsurvey import survey_index, write_reports
        out = args.out or str(cfg.world_dir / "acl-survey")
        print(f"Reading the permissions of the folders indexed in {cfg.db_path} (read-only) ...")
        s = survey_index(cfg.db_path, cfg.world or "docs", check_files=args.files, workers=args.workers)
        for f in write_reports(s, out):
            print(f"Written: {f}")
        print(f"{s.docs:,} documents, {len(s.rule_acl)} reading rules, {len(s.errors)} not readable.")
    elif args.command == "permissions":
        if cfg.access != "acl":
            print(f"World '{cfg.world}' has access = \"world\": nothing to refresh.")
            sys.exit(2)
        from .permissions import nobody_warning, refresh_permissions, write_change_report
        outs = [Path(o) for o in (args.out or [cfg.access_path])]
        print(f"Reading the permissions of the folders indexed in {cfg.db_path} (read-only) ...")
        r = refresh_permissions(cfg, outs, workers=args.workers)
        report = write_change_report(r, args.report_dir or cfg.world_dir / "acl-survey")
        print(f"{r.folders:,} folders, {r.rules} rules, {len(r.changed)} changed "
              f"({r.docs_affected:,} documents), {len(r.unreadable)} not readable; version {r.version}.")
        print(f"Previous rules read from: {r.previous_from or 'none (first refresh)'}.")
        if r.missing:
            print(f"{r.missing:,} folders not in this machine's index, re-read from the file server; "
                  f"{r.missing_dropped:,} dropped as deleted.")
        print(f"{r.allow_nobody:,} folders whose rule allows nobody after dropping local/builtin SIDs.")
        warning = nobody_warning(r)
        if warning:
            print("\n" + "!" * 78 + f"\n{warning}\n" + "!" * 78 + "\n")
        print(f"Report: {report}")
        for o in outs:
            print(f"Written: {o}")
    elif args.command == "status":
        from .tools import DocTools
        print(DocTools(cfg, _caller(args, cfg, parser)).index_status())
    elif args.command == "map":
        from .tools import DocTools
        print(DocTools(cfg).world_map())
    elif args.command == "knowledge":
        from .knowledge import check
        from .tools import DocTools
        tools = DocTools(cfg)
        if not tools.knowledge.cards() and not tools.knowledge.errors():
            print(f"There are no cards in {cfg.knowledge_path}/projects: nothing was checked. To check the "
                  "cards on the shared folder, run with --config <shared>\\config.toml.")
            sys.exit(1)
        con = tools._con()
        try:
            issues = check(tools.knowledge, con)
        finally:
            con.close()
        for i in issues:
            print(f"{i.file}: {i.level}: {i.message}")
        errors = sum(i.level == "error" for i in issues)
        cards = len(tools.knowledge.cards()) + len(tools.knowledge.errors())
        print(f"{cards} cards, {errors} errors, {len(issues) - errors} warnings ({cfg.knowledge_path})")
        if errors:
            sys.exit(1)
    elif args.command == "search":
        from .tools import DocTools
        print(DocTools(cfg, _caller(args, cfg, parser)).search(args.query, folder=args.folder, limit=args.limit, mode=args.mode))
    elif args.command == "read":
        from .tools import DocTools
        print(DocTools(cfg, _caller(args, cfg, parser)).read_document(args.path, args.start_page, args.end_page))


if __name__ == "__main__":
    main()
