"""FastAPI routes for hermes-hq-gbrain (Beta 0.1.0).

Mounted by the Hermes web server at ``/api/plugins/hermes-hq-gbrain/``.
Profile scoping (``?profile=``) flows through ``HERMES_HOME`` automatically.
"""
from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter()
_LOAD_LOCK = threading.Lock()
_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _sibling(mod_name: str, filename: str):
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    with _LOAD_LOCK:
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        path = _PLUGIN_ROOT / filename
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError(f"Cannot load {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(mod_name, None)
            raise
        return mod


def _store_mod():
    return _sibling("hermes_hq_gbrain_store", "store.py")


def _cli_mod():
    _store_mod()
    return _sibling("hermes_hq_gbrain_cli", "cli.py")


def _store():
    return _store_mod().GBrainStore()


def _client(settings: Optional[Dict[str, Any]] = None):
    cfg = settings if settings is not None else _store().get_settings()
    return _cli_mod().GBrainClient(
        gbrain_bin=cfg.get("gbrain_bin", ""),
        brain_dir=cfg.get("brain_dir", ""),
    )


class SettingsPatch(BaseModel):
    # The executable and database location are operator settings only.
    model_config = ConfigDict(extra="forbid")
    enabled: Optional[bool] = None
    allow_writes: Optional[bool] = None
    auto_recall: Optional[bool] = None
    max_results: Optional[int] = Field(default=None, ge=1, le=30)


class RememberRequest(BaseModel):
    fact: str = Field(..., min_length=1, max_length=2000)
    entity: str = Field(default="", max_length=160)
    kind: str = Field(default="fact", max_length=60)
    provenance: str = Field(default="Hermes HQ", max_length=300)
    visibility: Literal["private", "world"] = "private"


class PutPageRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=512000)
    reason: str = Field(default="Updated from Hermes HQ", max_length=300)
    expected_revision: Optional[str] = None


def _public_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    smod = _store_mod()
    return {
        "plugin": smod.PLUGIN_ID,
        "version": smod.PLUGIN_VERSION,
        "beta": True,
        "supports_private_facts": True,
        "settings": {k: settings[k] for k in ("enabled", "allow_writes", "auto_recall", "max_results")},
    }


@router.get("/status")
def get_status() -> Dict[str, Any]:
    settings = _store().get_settings()
    return {**_public_settings(settings), **_client(settings).status_snapshot()}


@router.patch("/settings")
def patch_settings(body: SettingsPatch) -> Dict[str, Any]:
    try:
        updated = _store().update_settings(body.model_dump(exclude_none=True))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Your gateway administrator manages this setting.") from exc
    return _public_settings(updated)


@router.get("/search")
def search_brain(
    q: str = Query(default=""),
    mode: str = Query(default="hybrid"),
    type: str = Query(default=""),
    limit: int = Query(default=12, ge=1, le=30),
) -> Dict[str, Any]:
    return _client().search(q, mode=mode, page_type=type, limit=limit)


@router.get("/pages")
def list_pages(
    type: str = Query(default=""),
    tag: str = Query(default=""),
    q: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=100),
) -> Dict[str, Any]:
    return _client().list_pages(page_type=type, tag=tag, query=q, limit=limit)


@router.get("/pages/{slug:path}")
def get_page(slug: str, source_id: str = "") -> Dict[str, Any]:
    res = _client().get_page(slug, source_id=source_id)
    if not res.get("ok"):
        status = 400 if res.get("error", "").startswith("Invalid ") else 404
        raise HTTPException(status_code=status, detail=res.get("error") or "Page not found.")
    return res


@router.put("/pages/{slug:path}")
def put_page(slug: str, body: PutPageRequest) -> Dict[str, Any]:
    res = _client().put_page(
        slug,
        body.content,
        reason=body.reason,
        expected_revision=body.expected_revision,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Could not save page.")
    return res


@router.get("/facts")
def get_facts(
    entity: str = Query(default=""),
    q: str = Query(default=""),
    limit: int = Query(default=25, ge=1, le=50),
) -> Dict[str, Any]:
    return _client().recall(entity=entity, query=q, limit=limit)


@router.post("/facts")
def create_fact(body: RememberRequest) -> Dict[str, Any]:
    res = _client().remember(
        body.fact,
        entity=body.entity,
        provenance=body.provenance,
        kind=body.kind,
        visibility=body.visibility,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "Could not save fact.")
    return res


@router.post("/sync")
def run_sync() -> Dict[str, Any]:
    res = _client().sync()
    if not res.get("ok"):
        raise HTTPException(status_code=409, detail=res.get("error") or "GBrain sync failed.")
    return res


@router.get("/doctor")
def run_doctor() -> Dict[str, Any]:
    return _client().doctor()
