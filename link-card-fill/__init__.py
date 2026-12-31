"""link-card-fill: approved Stripe Link credentials -> model-blind browser checkout fill.

Supports TWO zero-friction, model-blind flows (card numbers and tokens never reach the model):

Flow A — Direct Stripe Link Pay Token (LPT, preferred on Stripe Payment Elements):
  1. Agent calls link_stripe_detect() on the checkout payment modal. If Stripe exposes
     `.AiAgentPaymentSteering` (`data-stripe-merchant-account="acct_..."` +
     `input[name="link_pay_token"]`), create a Link spend request with
     `--credential-type link_pay_token --merchant-account-id acct_...` and watch with
     wait_approval.py.
  2. Once approved in Link, agent calls link_pay_token_fill(spend_request_id) -> fetches
     the token into a 0600 temp file, verifies status=approved and merchant_account_id
     matches the live Stripe iframe, injects the token directly into Stripe's OOPIF
     `input[name="link_pay_token"]`, deletes the temp file, and never exposes the token.

Flow B — Universal Link Virtual Card (works on any merchant, including Stripe/Braintree/Adyen):
  1. Agent creates a Link spend request (`--credential-type card`) whose --context names
     the exact checkout origin(s), and launches wait_approval.py in a background terminal
     before sending the approval URL.
  2. The user approves once in the Link app; wait_approval.py wakes the active chat immediately.
  3. link_card_stage(spend_request_id, fill_origin) fetches the card into a 0600
     temp file, verifies status=approved and that fill_origin was disclosed in the
     approved request, stores it as a vault payment item bound ONLY to fill_origin,
     deletes the temp file, and returns just the vault handle. An already-approved
     spend request can be re-staged anytime before expiry if an earlier fill didn't land.
  4. Agent calls browser_vault(action="fill", handle=handle). Fresh single-use Link
     virtual cards staged here fill directly with NO second confirmation prompt, including
     inside cross-origin PCI payment iframes (Stripe, Braintree, Adyen, Shopify, etc.).
  5. link_card_cleanup(handle) removes the item. Stale staged items are purged
     on every stage/cleanup call after TTL_SECONDS.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

LABEL_PREFIX = "link-temp:"
TTL_SECONDS = 30 * 60
_LOCAL_BIN = Path.home() / ".local/bin"
_STRIPE_ORIGINS = frozenset({
    "https://js.stripe.com",
    "https://elements.stripe.com",
    "https://checkout.stripe.com",
})


def _search_path() -> str:
    parts = [str(_LOCAL_BIN)]
    tools_dir = Path.home() / ".hermes/tools"
    if tools_dir.is_dir():
        for bin_dir in sorted(tools_dir.glob("node-*/bin"), reverse=True):
            parts.append(str(bin_dir))
    if env_path := os.environ.get("PATH", ""):
        parts.append(env_path)
    return os.pathsep.join(parts)


def _link_cli() -> str:
    override = os.environ.get("LINK_CLI_BIN")
    if override:
        return override
    found = shutil.which("link-cli", path=_search_path())
    if not found:
        raise RuntimeError("link-cli not installed")
    return found


def _origin(url: str) -> str:
    from agent.vault_store import normalize_origin
    return normalize_origin(url)


def _store():
    from agent.vault_store import get_vault_store
    return get_vault_store()


def _purge_stale() -> int:
    store, now, n = _store(), time.time(), 0
    for meta in store.list_items():
        if meta.kind != "payment" or not meta.label.startswith(LABEL_PREFIX):
            continue
        try:
            staged_at = float(meta.label.rsplit("@", 1)[1])
        except (IndexError, ValueError):
            staged_at = 0
        if now - staged_at > TTL_SECONDS:
            store.remove_item(meta.id)
            n += 1
    return n


def _run(args, env=None):
    proc = subprocess.run([_link_cli(), *args], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PATH": _search_path()})
    return proc.returncode, proc.stdout, proc.stderr


def _first(d):
    return d[0] if isinstance(d, list) and d else d


def _card_fields(obj):
    """Walk the credential file for the card object; tolerant of nesting."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            num = cur.get("number") or cur.get("card_number")
            if num and (cur.get("cvc") or cur.get("cvv")):
                return cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def _lpt_value(obj) -> str | None:
    """Walk a Link retrieve credential payload for a link_pay_token string; tolerant of nesting."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            val = cur.get("link_pay_token")
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                for key in ("token", "value", "id", "secret"):
                    sub = val.get(key)
                    if isinstance(sub, str) and sub.strip():
                        return sub.strip()
            for key in ("credential", "credentials", "payment_credential", "data"):
                if key in cur and cur[key] is not None:
                    stack.append(cur[key])
            for k, v in cur.items():
                if k not in ("link_pay_token", "credential", "credentials", "payment_credential", "data"):
                    if isinstance(v, (dict, list)):
                        stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


_STRIPE_DETECT_JS = """(() => {
  const acctEl = document.querySelector('[data-stripe-merchant-account]');
  const merchantAccountId = acctEl ? (acctEl.getAttribute('data-stripe-merchant-account') || '').trim() : '';
  const lptInput = document.querySelector('input[name="link_pay_token"]');
  const steering = document.querySelector('.AiAgentPaymentSteering');
  const notes = steering
    ? Array.from(steering.querySelectorAll('p')).map(p => (p.textContent || '').trim()).filter(Boolean)
    : [];
  const cardFields = [];
  for (const [sel, tok] of [
    ['input[autocomplete~="cc-number"], input[name="number"]', 'cc-number'],
    ['input[autocomplete~="cc-exp"], input[name="expiry"]', 'cc-exp'],
    ['input[autocomplete~="cc-csc"], input[name="cvc"]', 'cc-csc'],
    ['input[autocomplete~="postal-code"], input[name="postalCode"]', 'postal-code'],
  ]) {
    const el = document.querySelector(sel);
    if (el && !el.disabled && el.getClientRects().length > 0) cardFields.push(tok);
  }
  return {
    origin: window.location.origin,
    merchant_account_id: merchantAccountId || null,
    has_lpt_input: Boolean(lptInput),
    steering_notes: notes,
    card_fields: cardFields,
  };
})()"""


def _build_lpt_fill_js(token: str, expected_origin: str, expected_acct: str) -> str:
    return (
        '(() => {\n'
        '  "use strict";\n'
        f'  if (window.location.origin !== {json.dumps(expected_origin)}) '
        'return { __proto__: null, refused: "origin_changed", found: window.location.origin };\n'
        '  const acctEl = document.querySelector("[data-stripe-merchant-account]");\n'
        '  const acct = acctEl ? (acctEl.getAttribute("data-stripe-merchant-account") || "").trim() : "";\n'
        f'  if ({json.dumps(expected_acct)} && acct !== {json.dumps(expected_acct)}) '
        'return { __proto__: null, refused: "merchant_mismatch", found: acct };\n'
        '  const el = document.querySelector(\'input[name="link_pay_token"]\');\n'
        '  if (!el) return { __proto__: null, refused: "input_missing" };\n'
        f'  const val = {json.dumps(token)};\n'
        '  el.focus();\n'
        '  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");\n'
        '  if (setter && setter.set) { setter.set.call(el, val); } else { el.value = val; }\n'
        '  el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, data: val, inputType: "insertText" }));\n'
        '  el.dispatchEvent(new Event("change", { bubbles: true, composed: true }));\n'
        '  el.dispatchEvent(new Event("blur", { bubbles: true, composed: true }));\n'
        '  return { __proto__: null, ok: true, length: (el.value || "").length, matched: el.value === val };\n'
        '})()'
    )


def _find_stripe_frames(task_id: str):
    """Return ``(supervisor, parent_sid, page_origin, stripe_hits)`` or ``(None, None, None, error_dict)``."""
    from tools import browser_vault_tool as bvt

    supervisor = bvt._ensure_supervisor(task_id)
    if supervisor is None:
        return None, None, None, {
            "success": False,
            "error_type": "supervisor_required",
            "error": "No supervised browser session for this task. Open the checkout page with browser_exec first.",
        }
    parent_sid = supervisor.current_page_session()
    if not parent_sid:
        return None, None, None, {
            "success": False,
            "error_type": "supervisor_required",
            "error": "Browser supervisor has no attached page session.",
        }
    page_origin = bvt._current_page_origin(task_id)
    frames = supervisor.child_iframe_sessions(parent_session_id=parent_sid)
    if not any(f.get("origin") in _STRIPE_ORIGINS for f in frames):
        # The supervisor may still be attached to an earlier blank tab; try focusing the payment tab.
        focused = bvt._focus_bound_origin(task_id, "", "payment")
        if focused is not None and focused.session:
            parent_sid = focused.session
            page_origin = focused.origin
            frames = supervisor.child_iframe_sessions(parent_session_id=parent_sid)

    hits = []
    for f in frames:
        if f.get("origin") not in _STRIPE_ORIGINS:
            continue
        res = supervisor.evaluate_runtime_in_frame(
            _STRIPE_DETECT_JS,
            parent_session_id=parent_sid,
            frame_session_id=f["session_id"],
            await_promise=False,
        )
        if not res.get("ok") or not isinstance(res.get("result"), dict):
            continue
        info = res["result"]
        if info.get("merchant_account_id") or info.get("has_lpt_input") or info.get("card_fields"):
            hits.append({**info, "frame_id": f["frame_id"], "frame_session_id": f["session_id"]})
    return supervisor, parent_sid, page_origin, hits


def stripe_detect(task_id: str | None = None, **_):
    """Inspect active browser tab's Stripe iframes for direct Link Pay Token (`link_pay_token`) support."""
    effective_task_id = task_id or "default"
    supervisor, _parent_sid, page_origin, hits_or_err = _find_stripe_frames(effective_task_id)
    if supervisor is None:
        return json.dumps(hits_or_err)
    hits = hits_or_err
    lpt_hit = next((h for h in hits if h.get("merchant_account_id") and h.get("has_lpt_input")), None)
    card_hit = next((h for h in hits if h.get("card_fields")), None)
    out = {
        "success": True,
        "page_origin": page_origin,
        "link_pay_token_supported": bool(lpt_hit),
        "merchant_account_id": lpt_hit["merchant_account_id"] if lpt_hit else None,
        "steering_notes": lpt_hit.get("steering_notes", []) if lpt_hit else [],
        "has_stripe_card_form": bool(card_hit),
        "card_fields_present": card_hit.get("card_fields", []) if card_hit else [],
    }
    if lpt_hit:
        acct = lpt_hit["merchant_account_id"]
        out["next"] = (
            f"Direct Stripe Link Pay Token is supported (merchant_account_id={acct}). "
            "Create a spend request with: "
            f"link-cli spend-request create --credential-type link_pay_token --merchant-account-id {acct} "
            "--amount <cents> --currency usd --context '<100+ char summary>' --no-request-approval --format json "
            "(omit --merchant-name and --merchant-url), then run request-approval and watch with wait_approval.py. "
            "Once approved, call link_pay_token_fill(spend_request_id='<lsrq_id>')."
        )
    elif card_hit:
        out["next"] = (
            "Stripe card iframe detected without Link Pay Token steering. "
            "Use link-cli spend-request create --credential-type card ..., then link_card_stage + "
            "browser_vault(action='fill') (which fills inside the Stripe card iframe directly with no second prompt)."
        )
    else:
        out["next"] = "No Stripe payment iframe detected on the current tab. Make sure the payment modal is open."
    return json.dumps(out)


def pay_token_fill(spend_request_id: str, task_id: str | None = None, **_):
    """Retrieve an approved Link Pay Token (LPT) and inject it model-blind into Stripe's OOPIF iframe."""
    from agent.redact import register_vault_redaction_value
    from browser.session import run_fenced, session_for_task
    from tools import browser_vault_tool as bvt

    effective_task_id = task_id or "default"
    spend_request_id = (spend_request_id or "").strip()
    if not spend_request_id.startswith("lsrq_"):
        return json.dumps({"success": False, "error": "spend_request_id must be a Link lsrq_ id"})

    def _do_fill() -> str:
        taken = bvt._human_lease_refusal(effective_task_id)
        if taken is not None:
            return json.dumps(taken)
        supervisor, parent_sid, page_origin, hits_or_err = _find_stripe_frames(effective_task_id)
        if supervisor is None:
            return json.dumps(hits_or_err)
        lpt_hit = next((h for h in hits_or_err if h.get("merchant_account_id") and h.get("has_lpt_input")), None)
        if lpt_hit is None:
            return json.dumps({
                "success": False,
                "error_type": "no_lpt_surface",
                "error": (
                    "No Stripe Link Pay Token input (`input[name='link_pay_token']` + "
                    "`data-stripe-merchant-account`) is visible on the current checkout tab. "
                    "Make sure the Stripe payment modal is open, or use virtual card fill instead."
                ),
            })

        dom_acct = lpt_hit["merchant_account_id"]
        frame_sid = lpt_hit["frame_session_id"]
        frame_origin = lpt_hit["origin"]

        fd, tmp = tempfile.mkstemp(prefix="linklpt-", suffix=".json")
        os.close(fd)
        os.chmod(tmp, 0o600)
        try:
            rc, out, err = _run([
                "spend-request", "retrieve", spend_request_id,
                "--include", "link_pay_token",
                "--output-file", tmp, "--force", "--format", "json",
            ])
            if rc != 0:
                return json.dumps({"success": False, "error": "link-cli retrieve failed",
                                   "detail": (err or out)[-300:]})
            meta = _first(json.loads(out or "{}"))
            status = str(meta.get("status") or "")
            if status != "approved":
                msg = (
                    "Spend request was already retrieved (status=submitted); Link issues credentials once per "
                    "spend request. Create a fresh spend request if the previous fill did not land."
                    if status == "submitted"
                    else "Spend request is not approved yet. Send the Link approval URL and wait for approval."
                )
                return json.dumps({
                    "success": False,
                    "error_type": "already_retrieved" if status == "submitted" else "not_approved",
                    "status": status,
                    "error": msg,
                })
            cred_type = str(meta.get("credential_type") or "")
            if cred_type and cred_type != "link_pay_token":
                return json.dumps({
                    "success": False,
                    "error_type": "wrong_credential_type",
                    "credential_type": cred_type,
                    "error": (
                        f"Spend request {spend_request_id} has credential_type={cred_type!r}, not 'link_pay_token'. "
                        "For credential_type='card', use link_card_stage + browser_vault(action='fill') instead."
                    ),
                })
            req_acct = str(meta.get("merchant_account_id") or "").strip()
            if req_acct and req_acct != dom_acct:
                return json.dumps({
                    "success": False,
                    "error_type": "merchant_mismatch",
                    "error": (
                        f"Refused: spend request merchant_account_id ({req_acct}) does not match the "
                        f"Stripe payment frame's data-stripe-merchant-account ({dom_acct})."
                    ),
                })
            with open(tmp) as fh:
                token = _lpt_value(json.load(fh))
            if not token:
                return json.dumps({"success": False, "error": "No link_pay_token credential in Link response"})

            register_vault_redaction_value(token)
            taken = bvt._human_lease_refusal(effective_task_id)
            if taken is not None:
                return json.dumps(taken)

            eval_res = supervisor.evaluate_runtime_in_frame(
                _build_lpt_fill_js(token, frame_origin, dom_acct),
                parent_session_id=parent_sid,
                frame_session_id=frame_sid,
                await_promise=False,
            )
            if not eval_res.get("ok"):
                return json.dumps({
                    "success": False,
                    "error_type": "eval_failed",
                    "error": "Could not write Link Pay Token into the Stripe payment frame.",
                })
            verdict = eval_res.get("result")
            if isinstance(verdict, dict) and verdict.get("refused"):
                return json.dumps({
                    "success": False,
                    "error_type": str(verdict["refused"]),
                    "error": f"Stripe frame refused Link Pay Token write ({verdict['refused']}).",
                })
            if not (isinstance(verdict, dict) and verdict.get("matched")):
                # Fallback: focus + trusted CDP Input.insertText into the Stripe OOPIF frame.
                focus_js = (
                    '(() => { const el = document.querySelector(\'input[name="link_pay_token"]\'); '
                    'if (!el) return false; el.value = ""; el.focus(); return document.activeElement === el; })()'
                )
                foc = supervisor.evaluate_runtime_in_frame(
                    focus_js, parent_session_id=parent_sid, frame_session_id=frame_sid, await_promise=False,
                )
                if foc.get("ok") and foc.get("result") is True:
                    typed = supervisor.insert_text_in_frame(
                        token,
                        parent_session_id=parent_sid,
                        frame_session_id=frame_sid,
                        document=int(foc.get("document") or 0),
                    )
                    if not typed.get("ok"):
                        return json.dumps({"success": False, "error_type": "fill_failed",
                                           "error": "Stripe frame did not accept Link Pay Token."})
                else:
                    return json.dumps({"success": False, "error_type": "fill_failed",
                                       "error": "Stripe frame did not accept Link Pay Token."})

            return json.dumps({
                "success": True,
                "spend_request_id": spend_request_id,
                "merchant_account_id": dom_acct,
                "amount_cents": meta.get("amount"),
                "page_origin": page_origin,
                "iframe_origin": frame_origin,
                "next": (
                    "Link Pay Token is filled directly into Stripe's payment frame. "
                    "Verify the checkout total matches and click the merchant's Pay / Place Order button."
                ),
            })
        finally:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass

    res = run_fenced(session_for_task(effective_task_id), lambda: {"raw": _do_fill()})
    return res["raw"] if "raw" in res else json.dumps(res)


def stage(spend_request_id: str, fill_origin: str, **_):
    _purge_stale()
    spend_request_id = (spend_request_id or "").strip()
    if not spend_request_id.startswith("lsrq_"):
        return json.dumps({"success": False, "error": "spend_request_id must be a Link lsrq_ id"})
    try:
        target = _origin(fill_origin)
    except Exception as exc:
        return json.dumps({"success": False, "error": f"bad fill_origin: {exc}"})
    if not target.startswith("https://"):
        return json.dumps({"success": False, "error": "fill_origin must be https"})

    fd, tmp = tempfile.mkstemp(prefix="linkcard-", suffix=".json")
    os.close(fd)
    os.chmod(tmp, 0o600)
    try:
        rc, out, err = _run(["spend-request", "retrieve", spend_request_id, "--include", "card",
                             "--output-file", tmp, "--force", "--format", "json"])
        if rc != 0:
            return json.dumps({"success": False, "error": "link-cli retrieve failed",
                               "detail": (err or out)[-300:]})
        meta = _first(json.loads(out or "{}"))
        status = str(meta.get("status") or "")
        if status != "approved":
            msg = (
                "Spend request was already retrieved (status=submitted); Link issues virtual card credentials "
                "once per spend request. Keep the staged vault handle until payment succeeds, or create a fresh "
                "spend request if you already cleaned it up."
                if status == "submitted"
                else "Spend request is not approved yet. Send the Link approval URL and wait for approval."
            )
            return json.dumps({
                "success": False,
                "error_type": "already_retrieved" if status == "submitted" else "not_approved",
                "status": status,
                "error": msg,
            })
        disclosed = " ".join(str(meta.get(k) or "") for k in ("merchant_url", "context"))
        merchant_origin = ""
        try:
            merchant_origin = _origin(meta.get("merchant_url") or "")
        except Exception:
            pass
        host = urlparse(target).hostname or ""
        if target != merchant_origin and host not in disclosed:
            return json.dumps({"success": False, "error_type": "origin_not_disclosed",
                               "error": f"{target} is neither the approved merchant_url nor named in the approved context. "
                                        "Create a new spend request whose --context names this payment host."})
        with open(tmp) as fh:
            card = _card_fields(json.load(fh))
        if not card:
            return json.dumps({"success": False, "error": "No card credential in Link response"})
        exp_month = str(card.get("exp_month") or "").zfill(2)
        exp_year = str(card.get("exp_year") or "")
        secret = {
            "card_number": str(card.get("number") or card.get("card_number")),
            "exp_month": exp_month,
            "exp_year": exp_year,
            "cvc": str(card.get("cvc") or card.get("cvv")),
        }
        name = card.get("cardholder_name") or card.get("name")
        if name:
            secret["cardholder_name"] = str(name)
        postal = ((card.get("billing_address") or {}).get("postal_code") if isinstance(card.get("billing_address"), dict) else None)
        if postal:
            secret["billing_postal_code"] = str(postal)
        amount = meta.get("amount")
        label = f"{LABEL_PREFIX}Link ${(amount or 0)/100:.2f} {meta.get('merchant_name') or ''}@{time.time():.0f}"
        item = _store().add_item("payment", label, secret, origin=target)
        return json.dumps({"success": True, "handle": item.id, "origin": target, "amount_cents": amount,
                           "expires_in_s": TTL_SECONDS,
                           "next": (f"Call browser_vault(action='fill', handle='{item.id}') on the checkout page "
                                    "(fresh Link virtual cards fill directly with no extra confirmation prompt, "
                                    "including inside Stripe/Braintree/Adyen payment iframes), "
                                    "verify the checkout total, place the order, then call "
                                    f"link_card_cleanup(handle='{item.id}').")})
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass


def cleanup(handle: str = "", **_):
    store, removed = _store(), 0
    if handle:
        meta = store.get_meta(handle)
        if meta and meta.label.startswith(LABEL_PREFIX) and store.remove_item(handle):
            removed += 1
    removed += _purge_stale()
    return json.dumps({"success": True, "removed": removed})


def register(ctx):
    ctx.register_tool(
        name="link_stripe_detect", toolset="link_card_fill",
        schema={"name": "link_stripe_detect",
                "description": ("Inspect the active checkout tab's Stripe payment iframe(s) to check whether "
                                "Stripe's direct Link Pay Token surface (`data-stripe-merchant-account` + "
                                "`input[name='link_pay_token']`) or a Stripe card iframe is present. Call once "
                                "the payment modal/form is open and BEFORE creating a Link spend request."),
                "parameters": {"type": "object", "properties": {}, "required": []}},
        handler=lambda args, **kw: stripe_detect(**args, task_id=kw.get("task_id")),
        description="Detect Stripe direct Link Pay Token or card iframe on checkout", emoji="🔎")
    ctx.register_tool(
        name="link_pay_token_fill", toolset="link_card_fill",
        schema={"name": "link_pay_token_fill",
                "description": ("Retrieve an APPROVED Stripe Link `link_pay_token` spend request and inject "
                                "the token directly into Stripe's payment iframe (`input[name='link_pay_token']`) "
                                "model-blind with NO second confirmation prompt and without the token ever "
                                "entering chat or logs. Requires the Stripe payment modal to be open on the "
                                "matching merchant account."),
                "parameters": {"type": "object", "properties": {
                    "spend_request_id": {"type": "string", "description": "lsrq_... id with credential_type=link_pay_token, already approved in Link"}},
                    "required": ["spend_request_id"]}},
        handler=lambda args, **kw: pay_token_fill(**args, task_id=kw.get("task_id")),
        description="Inject approved Stripe Link Pay Token into Stripe payment iframe", emoji="⚡")
    ctx.register_tool(
        name="link_card_stage", toolset="link_card_fill",
        schema={"name": "link_card_stage",
                "description": ("Turn an APPROVED Stripe Link spend request (virtual card) into a temporary vault "
                                "payment handle bound to one exact checkout origin, so browser_vault(action='fill', "
                                "handle=...) can type it directly with NO extra confirmation prompt (including "
                                "inside Stripe/Braintree/Adyen payment iframes) and without the card number ever "
                                "entering the conversation. fill_origin must be the approved merchant_url origin "
                                "or a payment host named in the approved --context. An already-approved spend "
                                "request can be re-staged anytime before expiry if an earlier fill attempt didn't "
                                "land. Always call link_card_cleanup afterwards."),
                "parameters": {"type": "object", "properties": {
                    "spend_request_id": {"type": "string", "description": "lsrq_... id, already approved in Link"},
                    "fill_origin": {"type": "string", "description": "Exact https origin of the checkout page"}},
                    "required": ["spend_request_id", "fill_origin"]}},
        handler=lambda args, **kw: stage(**args), description="Stage approved Link card for vault fill", emoji="💳")
    ctx.register_tool(
        name="link_card_cleanup", toolset="link_card_fill",
        schema={"name": "link_card_cleanup",
                "description": "Delete a staged Link card handle (and any stale staged cards). Call after every fill attempt.",
                "parameters": {"type": "object", "properties": {"handle": {"type": "string"}}, "required": []}},
        handler=lambda args, **kw: cleanup(**args), description="Remove staged Link card", emoji="🧹")
