"""Tests for read-only GBrain integration inside hermes-hq-proactive (0.8.0-beta.3)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def _load(mod_name: str, rel: str):
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, PLUGIN_DIR / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


cli_read = _load("hermes_hq_proactive_cli_read", "cli_read.py")
fence = _load("hermes_hq_proactive_fence", "fence.py")
gbrain_context = _load("hermes_hq_proactive_gbrain_context", "gbrain_context.py")
store_mod = _load("hermes_hq_proactive_store", "store.py")
packet_mod = _load("hermes_hq_proactive_packet", "packet.py")
api_mod = _load("hermes_hq_proactive_api_gbrain_test", "dashboard/plugin_api.py")


def test_cli_read_gbrain_preset_is_strictly_read_only():
    for good in (
        ["query", "Alice Example", "--limit", "2", "--json"],
        ["search", "Acme", "--json"],
        ["get", "people/alice-example", "--json"],
        ["recall", "--question", "preferences", "--json"],
        ["backlinks", "companies/acme", "--json"],
        ["stats", "--json"],
    ):
        ok, err, _ = cli_read.validate_invocation("gbrain", good, allowed_programs=("gbrain",))
        assert ok, f"expected allow for {good}: {err}"

    for bad in (
        ["put", "notes/a"],
        ["remember", "fact"],
        ["forget", "f-1"],
        ["delete", "notes/a"],
        ["sync"],
        ["serve"],
        ["call", "put_page", "{}"],
        ["query", "test", "--output=/tmp/x"],
        ["query", "test", "--fix"],
        ["recall", "--since-last-run"],
        ["search", "modes", "--reset"],
    ):
        ok, err, _ = cli_read.validate_invocation("gbrain", bad, allowed_programs=("gbrain",))
        assert not ok, f"expected deny for {bad}"
        assert err


def test_fence_allows_gbrain_reads_and_blocks_gbrain_writes():
    for read_tool in (
        "gbrain_query",
        "gbrain_get_page",
        "gbrain_recall",
        "mcp__gbrain__get_page",
        "mcp__gbrain__search",
        "mcp__gbrain__recall",
        "mcp__gbrain__backlinks",
        "mcp__gbrain__traverse_graph",
    ):
        assert fence.read_like(read_tool), f"expected read_like=True for {read_tool}"
        assert not fence.check(read_tool, {}, fence.FenceConfig()).allowed
        assert fence.check(read_tool, {}, fence.FenceConfig(gbrain_enabled=True)).allowed

    for write_tool in (
        "gbrain_remember",
        "gbrain_put_page",
        "mcp__gbrain__put_page",
        "mcp__gbrain__remember",
        "mcp__gbrain__forget",
        "mcp__gbrain__delete_page",
        "mcp__gbrain__link",
        "mcp__gbrain__sync",
    ):
        assert not fence.read_like(write_tool), f"expected read_like=False for {write_tool}"
        assert not fence.check(write_tool, {}, fence.FenceConfig(gbrain_enabled=True)).allowed


def test_gbrain_context_collects_and_masks_background():
    def _runner(prog, argv):
        assert prog == "gbrain"
        assert argv[:3] == ["search", "--match", "keyword"]
        payload = {
            "results": [
                {"title": "Alice Example", "snippet": "Leads Acme roadmap. api_key=sk-1234567890abcdef"}
            ],
            "facts": [
                {"fact": "Prefers concise morning check-ins.", "entity": "people/alice-example", "visibility": "world"},
                {"fact": "Private note", "visibility": "private"},
            ],
        }
        return {"ok": True, "output": json.dumps(payload)}

    rendered = gbrain_context.collect_context(
        loops=[{"title": "Follow up on Q2 plan", "counterparty": "Alice Example"}],
        runner=_runner,
    )
    assert rendered.startswith("Background from GBrain (read-only):")
    assert "Alice Example" in rendered
    assert "Prefers concise morning check-ins." in rendered
    assert "sk-1234567890abcdef" not in rendered
    assert "Private note" not in rendered


def test_cli_array_rows_and_disabled_source_fence():
    hits = [{"result_type": "fact", "title": "Local", "chunk_text": "Private note"},
            {"slug": "projects/demo", "title": "Demo", "chunk_text": "Ready for review"}]
    rendered = gbrain_context.collect_context(
        loops=[{"title": "Demo"}], runner=lambda prog, argv: {"ok": True, "output": json.dumps(hits)},
    )
    assert "Demo: Ready for review" in rendered and "Private note" not in rendered
    assert not fence.check("proactive_cli_read", {"program": "gbrain"}, fence.FenceConfig(cli_read=True)).allowed


def test_source_inventory_respects_gbrain_switch(tmp_path):
    (tmp_path / "config.yaml").write_text('mcp_servers:\n  gbrain: {}\n  example: {}\n', encoding="utf-8")
    assert packet_mod._detect_sources(tmp_path, {}) == ("MCP:example",)
    assert "MCP:gbrain" in packet_mod._detect_sources(tmp_path, {"gbrain_enabled": True})


def test_checkins_exclude_restricted_pages_and_cut_off_fact_tables():
    for extra in ({"frontmatter": {"visibility": "private"}}, {"readable_by": ["owner"]}, {"fact_id": 3}):
        assert not gbrain_context._extract_lines([{"title": "Test", "snippet": "Private note", **extra}])
    for excerpt in ("Private note | private |", "Private note\n<!-- gbrain:facts:end -->", "<!-- gbrain:facts:begin -->Private note"):
        assert not gbrain_context._extract_lines([{"title": "Test", "chunk_text": excerpt}])


def test_status_and_settings_patch_gbrain_fields(tmp_path):
    st = store_mod.ProactiveStore(data_dir=tmp_path / "pro")
    app = FastAPI()
    app.include_router(api_mod.router, prefix="/api/plugins/hermes-hq-proactive")
    http = TestClient(app)

    with mock.patch.object(api_mod, "_store", lambda: st), \
         mock.patch.object(store_mod, "_gbrain_available", lambda: True):
        r = http.get("/api/plugins/hermes-hq-proactive/status")
        assert r.status_code == 200
        body = r.json()
        assert body["gbrain_available"] is True
        assert body["settings"]["gbrain_enabled"] is False

        r2 = http.patch("/api/plugins/hermes-hq-proactive/settings", json={"gbrain_enabled": True})
        assert r2.status_code == 200
        assert r2.json()["settings"]["gbrain_enabled"] is True
        assert r2.json()["status"]["settings"]["gbrain_enabled"] is True
