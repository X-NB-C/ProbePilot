"""Local gitignored LLM API key and default-vendor store (never committed to Git)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from probepilot.agent.providers import VENDOR_PRESETS

DEFAULT_STORE_FILENAME = "llm_keys.json"


def _store_path(workspace_root: Path | None = None) -> Path:
    root = (workspace_root or Path.cwd()).resolve()
    return root / DEFAULT_STORE_FILENAME


def mask_key(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}****{s[-4:]}"


def load_key_store(workspace_root: Path | None = None) -> dict[str, Any]:
    """Load local `llm_keys.json` if present."""
    p = _store_path(workspace_root)
    if not p.is_file():
        return {"active_vendor": "offline", "vendors": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"active_vendor": "offline", "vendors": {}}
        data.setdefault("active_vendor", "offline")
        data.setdefault("vendors", {})
        return data
    except Exception:
        return {"active_vendor": "offline", "vendors": {}}


def save_vendor_config(
    vendor_id: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    set_active: bool = False,
    active_vendor: str | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Persist vendor credentials/settings into gitignored `llm_keys.json`."""
    data = load_key_store(workspace_root)
    vendors = data.setdefault("vendors", {})

    if vendor_id and vendor_id in VENDOR_PRESETS:
        entry = dict(vendors.get(vendor_id) or {})
        if api_key is not None and api_key.strip() != "" and "****" not in api_key:
            entry["api_key"] = api_key.strip()
        if model is not None and model.strip() != "":
            entry["model"] = model.strip()
        if base_url is not None and base_url.strip() != "":
            entry["base_url"] = base_url.strip()
        vendors[vendor_id] = entry
        if set_active:
            data["active_vendor"] = vendor_id

    if active_vendor is not None:
        if active_vendor == "offline" or active_vendor in VENDOR_PRESETS:
            data["active_vendor"] = active_vendor

    p = _store_path(workspace_root)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return get_public_llm_status(workspace_root)


def resolve_vendor_credentials(
    vendor_id: str | None = None,
    workspace_root: Path | None = None,
) -> tuple[str, str | None, str | None, str | None]:
    """Resolve `(effective_vendor_id, api_key, model, base_url)` from local store + env vars."""
    data = load_key_store(workspace_root)
    vid = vendor_id or str(data.get("active_vendor") or "offline")
    if vid == "offline" or vid not in VENDOR_PRESETS:
        return "offline", None, None, None

    spec = VENDOR_PRESETS[vid]
    entry = (data.get("vendors") or {}).get(vid) or {}
    api_key = entry.get("api_key") or os.environ.get(spec.api_key_env) or ("ollama" if vid == "ollama" else None)
    model = entry.get("model") or spec.default_model
    base_url = entry.get("base_url") or (os.environ.get(spec.base_url_env) if spec.base_url_env else None) or spec.default_base_url
    return vid, api_key, model, base_url


def get_public_llm_status(workspace_root: Path | None = None) -> dict[str, Any]:
    """Return safe, masked vendor configuration status (never exposes plaintext API keys)."""
    data = load_key_store(workspace_root)
    active = str(data.get("active_vendor") or "offline")
    saved_vendors = data.get("vendors") or {}

    vendors_out: list[dict[str, Any]] = []
    for vid, spec in VENDOR_PRESETS.items():
        entry = saved_vendors.get(vid) or {}
        raw_key = entry.get("api_key") or os.environ.get(spec.api_key_env) or ""
        configured = bool(raw_key) or vid == "ollama"
        model_choices = (
            ["deepseek-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner"]
            if vid == "deepseek"
            else [spec.default_model]
        )
        cur_model = entry.get("model") or spec.default_model
        if cur_model not in model_choices:
            model_choices.insert(0, cur_model)
        vendors_out.append(
            {
                "vendor_id": vid,
                "display_name": spec.display_name,
                "protocol": spec.protocol,
                "default_model": spec.default_model,
                "model": cur_model,
                "model_choices": model_choices,
                "base_url": entry.get("base_url") or spec.default_base_url,
                "api_key_env": spec.api_key_env,
                "api_key_masked": mask_key(raw_key) if raw_key else "",
                "configured": configured,
                "is_active": vid == active,
            }
        )

    active_info = next((v for v in vendors_out if v["vendor_id"] == active), None)
    return {
        "active_vendor": active,
        "active_display_name": active_info["display_name"] if active_info else "本地离线规则引擎",
        "active_model": active_info["model"] if active_info else "deterministic",
        "active_configured": bool(active_info["configured"]) if active_info else True,
        "store_file": DEFAULT_STORE_FILENAME,
        "vendors": vendors_out,
    }
