"""Unit tests for hermes-hq-gbrain: CLI safety, settings, tools, hooks, and FastAPI routes."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _load(mod_name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(mod_name, PLUGIN_ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


gbrain_store = _load("hermes_hq_gbrain_store", "store.py")
gbrain_cli = _load("hermes_hq_gbrain_cli", "cli.py")
gbrain_init = _load("hermes_hq_gbrain_init", "__init__.py")
gbrain_api = _load("hermes_hq_gbrain_api", "dashboard/plugin_api.py")


def test_one_version_everywhere():
    plugin_yaml = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    manifest = json.loads((PLUGIN_ROOT / "dashboard/manifest.json").read_text(encoding="utf-8"))
    assert plugin_yaml["version"] == gbrain_store.PLUGIN_VERSION
    assert manifest["version"] == gbrain_store.PLUGIN_VERSION
    assert plugin_yaml["name"] == manifest["name"] == gbrain_store.PLUGIN_ID


def test_read_guard_refuses_mutating_commands_and_flags():
    for bad in (
        ["put", "notes/a"],
        ["remember", "secret"],
        ["forget", "f-1"],
        ["delete", "notes/a"],
        ["sync"],
        ["serve"],
        ["call", "put_page", "{}"],
        ["engine", "swap", "--to", "rust"],
        ["doctor", "--fix"],
        ["doctor", "--remediate"],
        ["query", "test", "--output=/tmp/x"],
    ):
        ok, reason = gbrain_cli.validate_read_args(bad)
        assert not ok, f"expected refusal for {bad}"
        assert reason

    for good in (
        ["version"],
        ["engine", "status", "--json"],
        ["doctor", "--tier", "ops", "--json"],
        ["query", "launch checklist", "--limit", "5", "--json"],
        ["get", "people/alice-example", "--include-content", "--json"],
        ["recall", "--question", "meeting notes", "--json"],
    ):
        ok, _ = gbrain_cli.validate_read_args(good)
        assert ok, f"expected allow for {good}"


def test_slug_validation():
    assert gbrain_cli.is_valid_slug("people/alice-example")
    assert gbrain_cli.is_valid_slug("projects/launch_2026.md")
    assert not gbrain_cli.is_valid_slug("../etc/passwd")
    assert not gbrain_cli.is_valid_slug("people/../secret")
    assert not gbrain_cli.is_valid_slug("-flag-injection")
    assert not gbrain_cli.is_valid_slug("")


def test_split_page_markdown():
    md = (
        "---\n"
        "title: Alice Example\n"
        "type: person\n"
        "---\n"
        "Alice leads engineering at Acme.\n\n"
        "## Timeline\n"
        "- 2026-03-01: Met to review roadmap.\n"
    )
    parts = gbrain_cli.split_page_markdown(md)
    assert parts["frontmatter"]["title"] == "Alice Example"
    assert parts["frontmatter"]["type"] == "person"
    assert "Alice leads engineering" in parts["compiled_truth"]
    assert "2026-03-01" in parts["timeline_markdown"]


def test_settings_store_defaults_and_atomic_updates(tmp_path):
    st = gbrain_store.GBrainStore(base_dir=tmp_path / "gbrain-hq")
    defaults = st.get_settings()
    assert defaults["enabled"] is True
    assert defaults["allow_writes"] is False
    assert defaults["auto_recall"] is False
    assert defaults["max_results"] == 8

    updated = st.update_settings({"allow_writes": True, "auto_recall": True, "max_results": 50})
    assert updated["allow_writes"] is True
    assert updated["auto_recall"] is True
    assert updated["max_results"] == 30  # clamped


def _fake_runner_factory(calls: List[List[str]]):
    def _runner(args: Sequence[str], stdin_text: Optional[str], timeout: float):
        argv = list(args)
        calls.append(argv)
        sub = argv[0]
        if sub == "version":
            return gbrain_cli.CommandResult(True, 0, "gbrain 0.60.823.0\n", "")
        if sub == "engine":
            return gbrain_cli.CommandResult(True, 0, '{"engine":"pglite"}', "", data={"engine": "pglite"})
        if sub == "stats":
            return gbrain_cli.CommandResult(True, 0, '{"total_pages":42}', "", data={"total_pages": 42})
        if sub == "health":
            return gbrain_cli.CommandResult(True, 0, '{"status":"ok"}', "", data={"status": "ok"})
        if sub == "query":
            data = {
                "results": [
                    {"slug": "people/alice-example", "title": "Alice Example", "type": "person", "snippet": "Leads Acme.", "score": 0.91}
                ],
                "facts": [{"id": "f-1", "fact": "Alice prefers morning calls.", "entity": "people/alice-example"}],
            }
            return gbrain_cli.CommandResult(True, 0, json.dumps(data), "", data=data)
        if sub == "list":
            data = {"pages": [{"slug": "people/alice-example", "title": "Alice Example", "type": "person"}]}
            return gbrain_cli.CommandResult(True, 0, json.dumps(data), "", data=data)
        if sub == "get":
            data = {
                "slug": "people/alice-example",
                "title": "Alice Example",
                "type": "person",
                "revision": "rev-7",
                "tags": ["vip"],
                "content": "---\ntitle: Alice Example\n---\nLeads Acme.\n\n## Timeline\n- 2026-03-01: Kickoff",
            }
            return gbrain_cli.CommandResult(True, 0, json.dumps(data), "", data=data)
        if sub == "backlinks":
            data = {"backlinks": [{"from_slug": "companies/acme", "title": "Acme", "link_type": "works_at"}]}
            return gbrain_cli.CommandResult(True, 0, json.dumps(data), "", data=data)
        if sub == "graph":
            data = {"nodes": [{"slug": "people/alice-example"}, {"slug": "projects/launch", "title": "Launch"}]}
            return gbrain_cli.CommandResult(True, 0, json.dumps(data), "", data=data)
        if sub == "timeline":
            data = {"entries": [{"date": "2026-03-01", "text": "Kickoff call"}]}
            return gbrain_cli.CommandResult(True, 0, json.dumps(data), "", data=data)
        if sub == "recall":
            data = {"facts": [{"id": "f-1", "fact": "Alice prefers morning calls.", "entity": "people/alice-example", "kind": "preference"}]}
            return gbrain_cli.CommandResult(True, 0, json.dumps(data), "", data=data)
        if sub == "remember":
            return gbrain_cli.CommandResult(True, 0, '{"id":"f-2"}', "", data={"id": "f-2"})
        if sub == "put":
            assert stdin_text is not None
            return gbrain_cli.CommandResult(True, 0, '{"revision":"rev-8"}', "", data={"revision": "rev-8"})
        if sub == "sync":
            return gbrain_cli.CommandResult(True, 0, '{"synced":true}', "", data={"synced": True})
        if sub == "doctor":
            data = {"score": 98, "checks": [{"name": "db", "status": "pass"}]}
            return gbrain_cli.CommandResult(True, 0, json.dumps(data), "", data=data)
        return gbrain_cli.CommandResult(False, 1, "", "unknown", error="unknown")

    return _runner


def test_client_and_fastapi_routes(monkeypatch, tmp_path):
    calls: List[List[str]] = []
    fake_client = gbrain_cli.GBrainClient(runner=_fake_runner_factory(calls))
    st = gbrain_store.GBrainStore(base_dir=tmp_path / "gbrain-hq")
    monkeypatch.setattr(gbrain_api, "_store", lambda: st)
    monkeypatch.setattr(gbrain_api, "_client", lambda settings=None: fake_client)

    app = FastAPI()
    app.include_router(gbrain_api.router, prefix="/api/plugins/hermes-hq-gbrain")
    http = TestClient(app)

    r = http.get("/api/plugins/hermes-hq-gbrain/status")
    assert r.status_code == 200
    body = r.json()
    assert body["installed"] is True
    assert body["ready"] is True
    assert body["stats"]["total_pages"] == 42
    assert body["settings"]["allow_writes"] is False

    r_patch = http.patch("/api/plugins/hermes-hq-gbrain/settings", json={"allow_writes": True, "auto_recall": True})
    assert r_patch.status_code == 200
    assert r_patch.json()["settings"]["allow_writes"] is True

    r_search = http.get("/api/plugins/hermes-hq-gbrain/search", params={"q": "Alice"})
    assert r_search.status_code == 200
    assert r_search.json()["results"][0]["slug"] == "people/alice-example"
    assert r_search.json()["facts"][0]["id"] == "f-1"

    r_page = http.get("/api/plugins/hermes-hq-gbrain/pages/people/alice-example")
    assert r_page.status_code == 200
    page = r_page.json()
    assert page["title"] == "Alice Example"
    assert page["backlinks"][0]["slug"] == "companies/acme"
    assert page["neighbors"][0]["slug"] == "projects/launch"

    r_bad = http.get("/api/plugins/hermes-hq-gbrain/pages/-bad-slug")
    assert r_bad.status_code == 400

    r_fact = http.post("/api/plugins/hermes-hq-gbrain/facts", json={"fact": "Prefers concise updates", "entity": "user"})
    assert r_fact.status_code == 200
    assert r_fact.json()["ok"] is True

    r_sync = http.post("/api/plugins/hermes-hq-gbrain/sync")
    assert r_sync.status_code == 200

    r_doc = http.get("/api/plugins/hermes-hq-gbrain/doctor")
    assert r_doc.status_code == 200
    assert r_doc.json()["score"] == 98


def test_write_tools_refused_when_allow_writes_off(monkeypatch, tmp_path):
    calls: List[List[str]] = []
    fake_client = gbrain_cli.GBrainClient(runner=_fake_runner_factory(calls))
    st = gbrain_store.GBrainStore(base_dir=tmp_path / "gbrain-hq")
    monkeypatch.setattr(gbrain_init, "_client_and_settings", lambda: (fake_client, st.get_settings()))

    out = json.loads(gbrain_init.handle_gbrain_remember({"fact": "Should not write"}))
    assert out["ok"] is False
    assert "off" in out["error"].lower()
    assert calls == []

    # Auto-recall stays silent when off
    assert gbrain_init.on_pre_llm_call(messages=[{"role": "user", "content": "Tell me about Alice at Acme"}]) is None

    # Turn auto-recall on -> injects bounded context in 1:1 chats, never in group chats
    st.update_settings({"auto_recall": True})
    ctx = gbrain_init.on_pre_llm_call(messages=[{"role": "user", "content": "Tell me about Alice at Acme"}])
    assert ctx is not None and "Alice prefers morning calls" in ctx["context"]
    assert gbrain_init.on_pre_llm_call(
        messages=[{"role": "user", "content": "Tell me about Alice at Acme"}],
        is_group=True,
    ) is None


def test_real_subprocess_execution_with_stub_binary(tmp_path):
    stub = tmp_path / "gbrain"
    stub.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"version\" ]; then echo 'gbrain 0.60.0-stub'; exit 0; fi\n"
        "if [ \"$1\" = \"query\" ]; then echo '{\"results\":[{\"slug\":\"notes/demo\",\"title\":\"Demo\",\"snippet\":\"Stub hit\"}]}'; exit 0; fi\n"
        "if [ \"$1\" = \"put\" ]; then cat >/dev/null; echo '{\"revision\":\"r2\"}'; exit 0; fi\n"
        "echo '{}' ; exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)

    client = gbrain_cli.GBrainClient(gbrain_bin=str(stub))
    assert client.binary == str(stub.resolve())
    snap = client.status_snapshot()
    assert snap["installed"] is True
    assert snap["cli_version"] == "gbrain 0.60.0-stub"
    res = client.search("demo")
    assert res["ok"] is True
    assert res["results"][0]["slug"] == "notes/demo"
    put_res = client.put_page("notes/demo", "# Demo\nUpdated body\n")
    assert put_res["ok"] is True
    assert put_res["result"]["revision"] == "r2"

