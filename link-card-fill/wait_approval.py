#!/usr/bin/env python3
"""Poll a pending Stripe Link spend request until approved, declined, expired, or timed out.

Never requests ``--include card`` or ``--include link_pay_token`` and never handles payment
credentials. Intended to be launched via ``terminal(background=true)`` right before sending the
Link approval URL so the active chat wakes up within seconds of the user tapping Approve in Link.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

_LOCAL_BIN = Path.home() / ".local/bin"
_PENDING_STATUSES = {"pending", "pending_approval", "awaiting_approval", "requires_approval"}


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


def _retrieve_status(spend_request_id: str) -> dict:
    env = {**os.environ, "PATH": _search_path()}
    proc = subprocess.run(
        [
            _link_cli(),
            "spend-request",
            "retrieve",
            spend_request_id,
            "--format",
            "json",
            "--filter-output",
            "id,status,amount,currency,merchant_name,merchant_url,expires_at",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    if proc.returncode != 0:
        return {"error": (proc.stderr or proc.stdout or "link-cli retrieve failed")[-300:]}
    parsed = json.loads(proc.stdout or "{}")
    if isinstance(parsed, list):
        parsed = parsed[0] if parsed else {}
    return parsed if isinstance(parsed, dict) else {}


def wait_for_approval(spend_request_id: str, timeout: float = 1800.0, interval: float = 3.0) -> dict:
    if not spend_request_id.startswith("lsrq_"):
        return {"id": spend_request_id, "status": "error", "error": "spend_request_id must start with lsrq_"}
    deadline = time.monotonic() + max(0.0, timeout)
    last_status = "pending_approval"
    consecutive_errors = 0
    while True:
        try:
            meta = _retrieve_status(spend_request_id)
        except Exception as exc:
            meta = {"error": str(exc)}
        if "error" in meta:
            consecutive_errors += 1
            if consecutive_errors >= 5 or time.monotonic() >= deadline:
                return {"id": spend_request_id, "status": "error", "error": meta["error"]}
        else:
            consecutive_errors = 0
            status = str(meta.get("status") or "").strip().lower()
            if status:
                last_status = status
            if status and status not in _PENDING_STATUSES:
                return {
                    "id": meta.get("id") or spend_request_id,
                    "status": status,
                    "amount": meta.get("amount"),
                    "currency": meta.get("currency"),
                    "merchant_name": meta.get("merchant_name"),
                    "merchant_url": meta.get("merchant_url"),
                    "expires_at": meta.get("expires_at"),
                }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"id": spend_request_id, "status": "timeout", "last_status": last_status}
        time.sleep(min(max(0.5, interval), remaining))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wait for a Link spend request to leave pending_approval.")
    parser.add_argument("spend_request_id", help="Link spend request id (lsrq_...)")
    parser.add_argument(
        "--timeout",
        type=float,
        default=1800.0,
        help="Max seconds to wait (default 1800, matching Link's 30m approval window)",
    )
    parser.add_argument("--interval", type=float, default=3.0, help="Poll interval in seconds (default 3)")
    args = parser.parse_args(argv)
    result = wait_for_approval(args.spend_request_id.strip(), timeout=args.timeout, interval=args.interval)
    print(json.dumps(result))
    return 0 if result.get("status") != "error" else 1


if __name__ == "__main__":
    raise SystemExit(main())
