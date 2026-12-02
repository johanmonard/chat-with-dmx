"""Service world (profile "service"): the after-sales department's share (O:\\ASA). Category = first folder
below the root (Documentation, Modernisations, Parts...), section = the folder below it, language from an
upper-case _FR/_DE/_EN tag in the file name."""

import asyncio

import pytest

from dmx_docs import store
from dmx_docs.facets import compute_service
from dmx_docs.indexer import run_index
from dmx_docs.tools import DocTools

quiet = lambda *a, **k: None  # noqa: E731
ROOT = r"\\s\ASA"


def test_category_section_and_language_from_the_path():
    f = compute_service(ROOT + r"\Modernisations\Offres\ACME\Offre_retrofit_FR.docx", ROOT)
    assert (f["category"], f["section"], f["language"]) == ("Modernisations", "Offres", "FR")
    f = compute_service(ROOT + r"\Parts\Liste.pdf", ROOT)
    assert (f["category"], f.get("section"), f.get("language")) == ("Parts", None, None)
    assert compute_service(ROOT + r"\lisez_moi.txt", ROOT) == {}          # a file at the root: no category
    assert compute_service(r"\\other\x\a.pdf", "") == {}                  # under no configured root


@pytest.fixture
def service(tmp_path, make_cfg):
    root = tmp_path / "ASA"
    (root / "Modernisations" / "Offres").mkdir(parents=True)
    (root / "Support Technique" / "Helpline").mkdir(parents=True)
    (root / "Modernisations" / "Offres" / "Retrofit_Paloma_FR.md").write_text(
        "## Retrofit\n\nRemplacement de la commande de la Paloma.", encoding="utf-8")
    (root / "Support Technique" / "Helpline" / "Paloma_alarm_EN.md").write_text(
        "## Alarm\n\nPaloma gripper alarm after restart.", encoding="utf-8")
    cfg = make_cfg(root, extensions=[".md"], world="service", world_title="Service", profile="service")
    run_index(cfg, progress=quiet)
    return cfg


def test_facets_filters_and_hit_lines(service):
    con = store.connect(service.db_path)
    rows = {r[0]: tuple(r[1:]) for r in con.execute(
        "SELECT d.name, f.category, f.section, f.language FROM docs d JOIN doc_facets f ON f.doc_id = d.id")}
    con.close()
    assert rows["Retrofit_Paloma_FR.md"] == ("Modernisations", "Offres", "FR")
    assert rows["Paloma_alarm_EN.md"] == ("Support Technique", "Helpline", "EN")
    t = DocTools(service)
    out = t.search("Paloma", mode="keyword", category="Support Technique")
    assert "Paloma_alarm_EN" in out and "Retrofit" not in out
    assert "category Support Technique · section Helpline · language EN" in out
    out = t.search("Paloma", mode="keyword", section="Offres")
    assert "Retrofit" in out and "Paloma_alarm" not in out
    assert "Retrofit" not in t.search("Paloma", mode="keyword", language="en")


def test_server_tools_instructions_and_world_map(service):
    from mcp import Client

    from dmx_docs.server import WORLD_MAP_LINE, build_server, instructions_for
    from dmx_docs.worldmap import live_overview

    async def run():
        async with Client(build_server(service)) as client:
            return {t.name: t for t in (await client.list_tools()).tools}

    tool = asyncio.run(run())["search"]
    props = (getattr(tool, "input_schema", None) or tool.inputSchema)["properties"]
    assert {"category", "section", "language", "pictures"} <= set(props)
    text = instructions_for(service)
    assert "after-sales" in text and WORLD_MAP_LINE in text
    con = store.connect(service.db_path)
    head = "\n".join(live_overview(con, service).head)
    con.close()
    assert "By category: " in head and "By language: " in head
