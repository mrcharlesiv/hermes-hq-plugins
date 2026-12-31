"""Unit tests for hermes-hq-push/link_wallet.py."""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import link_wallet


def test_validate_link_url_accepts_only_https_link_com():
    assert link_wallet._validate_link_url("https://app.link.com/device/setup?code=123") == "https://app.link.com/device/setup?code=123"
    assert link_wallet._validate_link_url("https://link.com/settings") == "https://link.com/settings"
    assert link_wallet._validate_link_url("http://app.link.com/device/setup") == ""
    assert link_wallet._validate_link_url("https://evil.example/app.link.com") == ""
    assert link_wallet._validate_link_url("javascript:alert(1)") == ""


def test_sanitize_cards_strips_secrets_and_sorts_default_first():
    raw = json.dumps([
        {
            "id": "csmrpd_2",
            "name": "Private Holder Name",
            "is_default": False,
            "card_details": {"brand": "visa", "last4": "4242"},
            "access_token": "tok_secret_should_never_leak",
        },
        {
            "id": "csmrpd_1",
            "name": "Private Holder Name",
            "is_default": True,
            "card_details": {"brand": "AMEX", "last4": "1001"},
        },
    ])
    cards = link_wallet._sanitize_cards(raw)
    assert cards == [
        {"id": "csmrpd_1", "brand": "amex", "last4": "1001", "is_default": True},
        {"id": "csmrpd_2", "brand": "visa", "last4": "4242", "is_default": False},
    ]
    dumped = json.dumps(cards)
    assert "Private Holder" not in dumped
    assert "tok_secret" not in dumped


def test_state_redacts_tokens_and_reports_cards(tmp_path):
    (tmp_path / "config.yaml").write_text(
        "plugins:\n  enabled:\n    - link-card-fill\nmcp_servers:\n  link-cli:\n    command: /usr/local/bin/node\n    enabled: true\n",
        encoding="utf-8",
    )

    def fake_run(argv, *, home=None, timeout=30.0):
        if "--version" in argv:
            return 0, "1.7.1\n", ""
        if argv[1:3] == ["auth", "status"]:
            return 0, json.dumps([{"authenticated": True, "access_token": "secret_tok_999", "credentials_path": "/secret/path"}]), ""
        if argv[1:3] == ["payment-methods", "list"]:
            return 0, json.dumps([{"id": "pm_1", "is_default": True, "card_details": {"brand": "visa", "last4": "4242"}}]), ""
        return 1, "", "unexpected"

    with patch.object(link_wallet, "_find_bin", side_effect=lambda name, home=None: "/usr/local/bin/link-cli" if name == "link-cli" else "/usr/local/bin/npm"), \
         patch.object(link_wallet, "_run_cmd", side_effect=fake_run):
        res = link_wallet.state(tmp_path)

    assert res["supported"] is True
    assert res["cli_installed"] is True
    assert res["cli_version"] == "1.7.1"
    assert res["plugin_enabled"] is True
    assert res["mcp_configured"] is True
    assert res["authenticated"] is True
    assert res["cards"] == [{"id": "pm_1", "brand": "visa", "last4": "4242", "is_default": True}]
    assert "secret_tok_999" not in json.dumps(res)
    assert "/secret/path" not in json.dumps(res)


def test_connect_job_authorize_then_poll_to_done(tmp_path):
    (tmp_path / "config.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    auth_calls = {"n": 0}

    def fake_run(argv, *, home=None, timeout=30.0):
        if argv[1:3] == ["auth", "status"]:
            auth_calls["n"] += 1
            if auth_calls["n"] < 3:
                return 0, json.dumps({"authenticated": False, "pending": True}), ""
            return 0, json.dumps({"authenticated": True, "access_token": "secret_tok"}), ""
        if argv[1:3] == ["auth", "login"]:
            return 0, json.dumps({
                "verification_url": "https://app.link.com/device/setup?code=demo",
                "phrase": "bright-river-stone",
            }), ""
        if argv[1:3] == ["payment-methods", "list"]:
            return 0, json.dumps([{"id": "pm_9", "is_default": True, "card_details": {"brand": "amex", "last4": "8888"}}]), ""
        return 0, "", ""

    with patch.object(link_wallet, "_find_bin", return_value="/usr/local/bin/link-cli"), \
         patch.object(link_wallet, "_ensure_config"), \
         patch.object(link_wallet, "_run_cmd", side_effect=fake_run), \
         patch.object(link_wallet, "_AUTH_POLL_INTERVAL_S", 0.01):
        started = link_wallet.start_connect(tmp_path)
        jid = started["job"]
        seen_states = {started["state"]}
        deadline = time.monotonic() + 3.0
        snap = started
        while time.monotonic() < deadline:
            snap = link_wallet.get_job(jid)
            seen_states.add(snap["state"])
            if snap["state"] in ("done", "failed"):
                break
            time.sleep(0.01)

    assert snap["state"] == "done"
    assert snap["cards"] == [{"id": "pm_9", "brand": "amex", "last4": "8888", "is_default": True}]
    assert "secret_tok" not in json.dumps(snap)


def test_disconnect_calls_logout(tmp_path):
    calls = []

    def fake_run(argv, *, home=None, timeout=30.0):
        calls.append(argv)
        return 0, "Logged out", ""

    with patch.object(link_wallet, "_find_bin", return_value="/usr/local/bin/link-cli"), \
         patch.object(link_wallet, "_run_cmd", side_effect=fake_run):
        res = link_wallet.disconnect(tmp_path)

    assert res == {"ok": True, "authenticated": False}
    assert calls == [["/usr/local/bin/link-cli", "auth", "logout"]]
