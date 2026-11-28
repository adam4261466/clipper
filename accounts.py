"""Thin wrappers around the shared publishing-account registry.

Clipper stays usable when the registry is not present: every helper degrades
gracefully (empty lists / unchanged settings) as long as no account was
explicitly requested.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

# The registry lives one directory above clipper/ (next to flow/).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    import shared_accounts as registry  # type: ignore
except Exception:  # pragma: no cover - optional dependency for single-account use
    registry = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent


def _require_registry() -> Any:
    if registry is None:
        raise ValueError("Shared accounts registry is unavailable; cannot resolve an account")
    return registry


def list_accounts(workflow: str = "clipper") -> list[dict[str, Any]]:
    """Return normalized accounts for a workflow (empty if registry is absent)."""

    if registry is None:
        return []
    try:
        return list(registry.list_accounts(workflow=workflow))
    except Exception:
        return []


def groups(workflow: str = "clipper") -> list[dict[str, Any]]:
    """Collapse platform-specific registry accounts into one brand per group.

    The Clipper UI publishes to a brand ("gaming", "podcast"); the registry still
    stores one account per platform.  Each group keeps a representative account
    id for settings lookup plus the enabled platforms owned by that brand.
    """

    collected: dict[tuple[str, str], dict[str, Any]] = {}
    for account in list_accounts(workflow):
        key = (str(account.get("workflow") or workflow), str(account.get("brand") or ""))
        group = collected.setdefault(
            key,
            {
                "workflow": key[0],
                "brand": key[1],
                "brand_label": str(
                    account.get("brand_label")
                    or account.get("brand")
                    or account.get("label")
                    or key[1]
                ),
                "accounts": [],
            },
        )
        group["accounts"].append(account)

    result: list[dict[str, Any]] = []
    for group in collected.values():
        all_accounts = group.pop("accounts")
        enabled = [item for item in all_accounts if item.get("enabled", True)]
        ordered = sorted(
            enabled or all_accounts,
            key=lambda item: (
                0 if str(item.get("platform") or "").lower() == "youtube" else 1,
                str(item.get("id") or ""),
            ),
        )
        group["id"] = str(ordered[0].get("id") or "") if ordered else ""
        group["label"] = str(group["brand_label"] or group["brand"])
        group["account_ids"] = [str(item.get("id") or "") for item in ordered]
        group["platforms"] = [
            str(item.get("platform") or "").strip().lower()
            for item in ordered
            if str(item.get("platform") or "").strip().lower()
        ]
        group["enabled"] = bool(enabled)
        result.append(group)
    return sorted(result, key=lambda item: (item["workflow"], item["brand"]))


def get(account_id: str | None) -> dict[str, Any] | None:
    """Resolve an account id.  Empty means legacy; unknown ids raise ValueError."""

    account_id = str(account_id or "").strip()
    if not account_id:
        return None
    reg = _require_registry()
    account = reg.get_account(account_id)
    if not account:
        raise ValueError(f"Unknown account id: {account_id!r}")
    return account


def current_account_id(settings: dict[str, Any] | None = None) -> str:
    """Process env wins over settings.json so CLI --account can override it."""

    env_id = str(os.environ.get("CLIPPER_ACCOUNT_ID") or "").strip()
    if env_id:
        return env_id
    if settings:
        return str(settings.get("account_id") or "").strip()
    return ""


def apply_environment(account_id: str | None) -> dict[str, str]:
    """Export the account's isolated env vars; return the applied mapping."""

    account_id = str(account_id or "").strip()
    if not account_id:
        return {}
    get(account_id)  # validates and raises ValueError for unknown ids
    reg = _require_registry()
    env = reg.account_env(account_id)
    os.environ.update(env)
    return dict(env)


def apply_to_settings(
    settings: dict[str, Any], account_id: str | None = None
) -> dict[str, Any]:
    """Mutate ``settings`` with a shared account's storage / publishing config."""

    account_id = str(account_id or current_account_id(settings)).strip()
    if not account_id:
        return settings
    account = get(account_id)  # raises ValueError for unknown ids
    reg = _require_registry()

    settings["account_id"] = account["id"]
    data_dir = Path(str(account.get("data_dir") or ""))
    if not data_dir.is_absolute():
        data_dir = PROJECT_ROOT.parent / data_dir
    settings["data_dir"] = str(data_dir)

    platform = str(account.get("platform") or "youtube").strip().lower()
    pair_ids = {platform: account["id"]}
    try:
        for pair in reg.list_accounts(
            workflow=account["workflow"], brand=account["brand"]
        ):
            pair_ids[str(pair.get("platform") or "").strip().lower()] = pair["id"]
    except Exception:
        pass

    for pair_platform, pair_id in pair_ids.items():
        pair = account if pair_id == account["id"] else reg.get_account(pair_id)
        if not pair:
            continue
        upper = pair_platform.upper()
        settings[f"{pair_platform}_cdp_url"] = str(pair.get("cdp") or "")
        settings[f"{pair_platform}_chrome_profile"] = str(pair.get("profile") or "")

    settings["publish_time"] = str(account.get("publish_time") or settings.get("publish_time") or "10:00")
    settings["shorts_per_day"] = int(
        account.get("shorts_per_day") or settings.get("shorts_per_day") or 3
    )
    # An explicit value (including an empty one) wins over the legacy base so
    # each brand's popular-video finder searches its own content focus.
    for key in (
        "scout_search_query",
        "scout_language",
        "scout_max_age_hours",
        "scout_min_duration_seconds",
        "scout_batch_size",
        "scout_max_candidates",
    ):
        if key in account:
            settings[key] = account.get(key)
    return settings


def stats(account_id: str | None) -> dict[str, Any]:
    """Queue / manifest statistics for one clipper account."""

    account = get(account_id)
    if not account:
        return {}
    try:
        return dict(_require_registry().account_stats(account))
    except Exception:
        # The shared registry can choke on an unexpected manifest status; Clipper
        # must still return a usable payload instead of breaking the caller.
        return {
            "queued": 0,
            "running": 0,
            "scheduled": 0,
            "uploaded": 0,
            "failed": 0,
            "tracked": 0,
            "last_scrape": None,
            "last_scrape_error": "account stats unavailable",
            "cdp_ready": False,
        }
