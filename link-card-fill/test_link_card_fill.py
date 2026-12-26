"""Unit tests for link-card-fill plugin (direct Stripe LPT + virtual card staging)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch


def _load_plugin():
    path = Path(__file__).parent / "__init__.py"
    spec = importlib.util.spec_from_file_location("link_card_fill_plugin", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class _FakeSup:
    def __init__(self, frame_info: dict, write_result: dict | None = None):
        self._frame_info = frame_info
        self._write_result = write_result or {"ok": True, "length": 20, "matched": True}
        self.writes: list[str] = []

    def current_page_session(self):
        return "page-1"

    def child_iframe_sessions(self, *, parent_session_id=None):
        return [{
            "frame_id": "stripe-1",
            "session_id": "stripe-sid-1",
            "url": "https://js.stripe.com/v3/elements-inner-accessory-target.html",
            "origin": "https://js.stripe.com",
            "name": "Secure payment input frame",
        }]

    def evaluate_runtime(self, expr, **_):
        return {"ok": True, "result": "https://shop.example/checkout?payment", "document": 1}

    def evaluate_runtime_in_frame(self, expr, *, parent_session_id, frame_session_id, **_):
        if "AiAgentPaymentSteering" in expr:
            return {"ok": True, "result": dict(self._frame_info), "document": 1}
        self.writes.append(expr)
        return {"ok": True, "result": dict(self._write_result), "document": 1}


def test_lpt_value_extracts_nested_token():
    mod = _load_plugin()
    assert mod._lpt_value({"link_pay_token": "lpt_test_abc123"}) == "lpt_test_abc123"
    assert mod._lpt_value({"credential": {"link_pay_token": {"token": "lpt_test_xyz"}}}) == "lpt_test_xyz"
    assert mod._lpt_value([{"data": {"link_pay_token": "lpt_list_1"}}]) == "lpt_list_1"


def test_stripe_detect_reports_lpt_and_card_fields():
    mod = _load_plugin()
    sup = _FakeSup({
        "origin": "https://js.stripe.com",
        "merchant_account_id": "acct_1ExampleMerchant",
        "has_lpt_input": True,
        "steering_notes": ["Payment amount: $50.00", "Currency: usd"],
        "card_fields": ["cc-number", "cc-exp", "cc-csc", "postal-code"],
    })
    with patch("tools.browser_vault_tool._ensure_supervisor", return_value=sup), \
         patch("tools.browser_vault_tool._current_page_origin", return_value="https://shop.example"):
        out = json.loads(mod.stripe_detect(task_id="t1"))
    assert out["success"] is True
    assert out["link_pay_token_supported"] is True
    assert out["merchant_account_id"] == "acct_1ExampleMerchant"
    assert out["card_fields_present"] == ["cc-number", "cc-exp", "cc-csc", "postal-code"]


def test_pay_token_fill_injects_model_blind_and_redacts():
    from agent import redact

    mod = _load_plugin()
    sup = _FakeSup({
        "origin": "https://js.stripe.com",
        "merchant_account_id": "acct_1ExampleMerchant",
        "has_lpt_input": True,
        "steering_notes": [],
        "card_fields": ["cc-number"],
    })
    secret_tok = "lpt_test_supersecret_999888777"

    def fake_run(args):
        out_idx = args.index("--output-file") + 1
        Path(args[out_idx]).write_text(json.dumps({"link_pay_token": secret_tok}))
        meta = [{
            "id": "lsrq_123",
            "status": "approved",
            "credential_type": "link_pay_token",
            "merchant_account_id": "acct_1ExampleMerchant",
            "amount": 5000,
        }]
        return 0, json.dumps(meta), ""

    try:
        with patch("tools.browser_vault_tool._ensure_supervisor", return_value=sup), \
             patch("tools.browser_vault_tool._current_page_origin", return_value="https://shop.example"), \
             patch("tools.browser_vault_tool._human_lease_refusal", return_value=None), \
             patch("browser.session.session_for_task", return_value={"features": {"local": True}}), \
             patch("browser.session.run_fenced", side_effect=lambda _s, fn: fn()), \
             patch.object(mod, "_run", side_effect=fake_run):
            raw = mod.pay_token_fill("lsrq_123", task_id="t1")
        out = json.loads(raw)
        assert out["success"] is True
        assert out["merchant_account_id"] == "acct_1ExampleMerchant"
        assert secret_tok not in raw
        assert sup.writes and secret_tok in sup.writes[0]
        assert secret_tok not in redact.redact_sensitive_text(f"echo {secret_tok}")
    finally:
        redact.clear_vault_redaction_values()


def test_pay_token_fill_refuses_merchant_account_mismatch():
    mod = _load_plugin()
    sup = _FakeSup({
        "origin": "https://js.stripe.com",
        "merchant_account_id": "acct_DOM_ACTUAL",
        "has_lpt_input": True,
        "steering_notes": [],
        "card_fields": [],
    })

    def fake_run(args):
        out_idx = args.index("--output-file") + 1
        Path(args[out_idx]).write_text(json.dumps({"link_pay_token": "lpt_should_not_write"}))
        meta = [{
            "id": "lsrq_999",
            "status": "approved",
            "credential_type": "link_pay_token",
            "merchant_account_id": "acct_OTHER_MERCHANT",
            "amount": 5000,
        }]
        return 0, json.dumps(meta), ""

    with patch("tools.browser_vault_tool._ensure_supervisor", return_value=sup), \
         patch("tools.browser_vault_tool._current_page_origin", return_value="https://shop.example"), \
         patch("tools.browser_vault_tool._human_lease_refusal", return_value=None), \
         patch("browser.session.session_for_task", return_value={"features": {"local": True}}), \
         patch("browser.session.run_fenced", side_effect=lambda _s, fn: fn()), \
         patch.object(mod, "_run", side_effect=fake_run):
        out = json.loads(mod.pay_token_fill("lsrq_999", task_id="t1"))
    assert out["success"] is False
    assert out["error_type"] == "merchant_mismatch"
    assert sup.writes == []


def test_pay_token_fill_reports_already_retrieved_submitted_status():
    mod = _load_plugin()
    sup = _FakeSup({
        "origin": "https://js.stripe.com",
        "merchant_account_id": "acct_1ExampleMerchant",
        "has_lpt_input": True,
        "steering_notes": [],
        "card_fields": [],
    })

    def fake_run(args):
        meta = [{
            "id": "lsrq_used",
            "status": "submitted",
            "credential_type": "link_pay_token",
            "merchant_account_id": "acct_1ExampleMerchant",
            "amount": 5000,
        }]
        return 0, json.dumps(meta), ""

    with patch("tools.browser_vault_tool._ensure_supervisor", return_value=sup), \
         patch("tools.browser_vault_tool._current_page_origin", return_value="https://shop.example"), \
         patch("tools.browser_vault_tool._human_lease_refusal", return_value=None), \
         patch("browser.session.session_for_task", return_value={"features": {"local": True}}), \
         patch("browser.session.run_fenced", side_effect=lambda _s, fn: fn()), \
         patch.object(mod, "_run", side_effect=fake_run):
        out = json.loads(mod.pay_token_fill("lsrq_used", task_id="t1"))
    assert out["success"] is False
    assert out["error_type"] == "already_retrieved"
    assert sup.writes == []
