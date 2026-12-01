"""Build the relay extensions: python scripts/build_extensions.py <world>... [--out dist] [--version 1.0.0]
   or: python scripts/build_extensions.py --config config.toml [--out dist]   (every world of the config)
   [--server NAME] [--allowed-hosts A,B]

Writes <out>/dmx-<world>.mcpb for each world: a zip (forward-slash entry names) holding manifest.json
and server/dmx-relay.ps1. The server name and the file servers documents may be opened from are written
into the extension: installing it asks nothing. To change them, build again with a higher --version and
upload that as a new version.
"""

import argparse
import re
import sys
import zipfile
from pathlib import Path

RELAY = Path(__file__).resolve().parents[1] / "relay"
SERVER = "dmx-ws-vm01.rotzingerag.local"   # full name: a drive mapped to dmx-ws-vm01 as another account is not reused
ALLOWED_HOSTS = "DMX-FS01,DMX-FS01.rotzingerag.local"
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")


def build(worlds: list[str], out: Path, version: str = "1.0.0", server: str = SERVER,
          allowed_hosts: str = ALLOWED_HOSTS) -> list[Path]:
    hosts = [h for h in allowed_hosts.split(",") if h]
    if not HOST.fullmatch(server) or not all(HOST.fullmatch(h) for h in hosts):
        raise ValueError("server and allowed hosts: machine names only (letters, digits, '.', '-')")
    template = (RELAY / "manifest.template.json").read_text(encoding="utf-8")
    template = template.replace("@SERVER@", server).replace("@ALLOWED_HOSTS@", ",".join(hosts))
    script = (RELAY / "dmx-relay.ps1").read_bytes()
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for world in worlds:
        manifest = template.replace("@WORLD@", world).replace("@VERSION@", version)
        target = out / f"dmx-{world}.mcpb"
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest.json", manifest.encode("utf-8"))
            z.writestr("server/dmx-relay.ps1", script)
        written.append(target)
    return written


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("worlds", nargs="*")
    ap.add_argument("--config", help="config.toml: build one extension per world it defines")
    ap.add_argument("--out", default="dist")
    ap.add_argument("--version", default="1.0.0")
    ap.add_argument("--server", default=SERVER, help=f"machine of the central server (default {SERVER})")
    ap.add_argument("--allowed-hosts", default=ALLOWED_HOSTS,
                    help=f"file servers documents may be opened from, comma-separated (default {ALLOWED_HOSTS})")
    a = ap.parse_args()
    worlds = list(a.worlds)
    if a.config:
        from dmx_docs.central import world_names
        worlds += world_names(Path(a.config))
    if not worlds:
        sys.exit(__doc__)
    for t in build(worlds, Path(a.out), a.version, a.server, a.allowed_hosts):
        print(f"Written: {t}")


if __name__ == "__main__":
    main()
