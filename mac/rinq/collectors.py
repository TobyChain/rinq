from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable

from .state import clamp_pct
from . import config as config_mod
from . import sources


def _mock(_cfg: dict) -> list[dict[str, Any]]:
    t = int(time.time())
    return [
        {
            "id": "codex-5h",
            "label": "Codex 5h",
            "vendor": "codex",
            "kind": "window",
            "usedPercent": clamp_pct(68),
            "usedValue": 68,
            "totalValue": 100,
            "valueUnit": "percent",
            "resetsAt": t + 176 * 60,
            "windowMins": 300,
            "accent": "blue",
        },
        {
            "id": "codex-week",
            "label": "Codex week",
            "vendor": "codex",
            "kind": "window",
            "usedPercent": clamp_pct(42),
            "usedValue": 42,
            "totalValue": 100,
            "valueUnit": "percent",
            "resetsAt": t + 3 * 86400,
            "windowMins": 10080,
            "accent": "indigo",
        },
        {
            "id": "openai-api",
            "label": "OpenAI API",
            "vendor": "openai",
            "kind": "budget",
            "usedPercent": clamp_pct(37),
            "spentUsd": 7.42,
            "budgetUsd": 20.0,
            "usedValue": 7.42,
            "totalValue": 20.0,
            "valueUnit": "USD",
            "resetsAt": t + 20 * 86400,
            "windowMins": 43200,
            "accent": "green",
        },
        {
            "id": "deepseek-balance",
            "label": "DeepSeek",
            "vendor": "deepseek",
            "kind": "balance",
            "usedPercent": clamp_pct(34),
            "remainingPercent": clamp_pct(66),
            "remaining": 13.2,
            "currency": "CNY",
            "usedValue": 6.8,
            "totalValue": 20.0,
            "valueUnit": "CNY",
            "accent": "teal",
        },
        {
            "id": "moonshot-balance",
            "label": "Kimi",
            "vendor": "moonshot",
            "kind": "balance",
            "usedPercent": clamp_pct(55),
            "remainingPercent": clamp_pct(45),
            "remaining": 22.5,
            "currency": "CNY",
            "usedValue": 27.5,
            "totalValue": 50.0,
            "valueUnit": "CNY",
            "accent": "purple",
        },
        {
            "id": "zhipu-balance",
            "label": "GLM",
            "vendor": "zhipu",
            "kind": "balance",
            "usedPercent": clamp_pct(70),
            "remainingPercent": clamp_pct(30),
            "remaining": 15.0,
            "currency": "CNY",
            "usedValue": 35.0,
            "totalValue": 50.0,
            "valueUnit": "CNY",
            "accent": "red",
        },
        {
            "id": "minimax-balance",
            "label": "MiniMax",
            "vendor": "minimax",
            "kind": "balance",
            "usedPercent": None,
            "remainingPercent": None,
            "status": "unknown",
            "currency": "CNY",
            "accent": "orange",
        },
        {
            "id": "xiaomi-balance",
            "label": "MiMo",
            "vendor": "xiaomi",
            "kind": "balance",
            "usedPercent": None,
            "remainingPercent": None,
            "status": "unknown",
            "currency": "CNY",
            "accent": "orange",
        },
        {
            "id": "anthropic-api",
            "label": "Claude API",
            "vendor": "anthropic",
            "kind": "budget",
            "usedPercent": None,
            "remainingPercent": None,
            "status": "unknown",
            "budgetUsd": 20.0,
            "accent": "orange",
        },
        {
            "id": "jina-balance",
            "label": "Jina",
            "vendor": "jina",
            "kind": "balance",
            "usedPercent": clamp_pct(18),
            "remainingPercent": clamp_pct(82),
            "remaining": 8_200_000,
            "currency": "tokens",
            "usedValue": 1_800_000,
            "totalValue": 10_000_000,
            "valueUnit": "tokens",
            "accent": "teal",
        },
    ]


def _get_json(
    url: str,
    key: str,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    headers = {"Authorization": f"Bearer {key}"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, OSError) as exc:
        # Silent failures hide real causes (a long-lived daemon can lose its
        # outbound network after sleep/wake and show only "quota unavailable"
        # for hours). Log the URL and exception class; never the key or body.
        # Jina passes its key in the query string; exceptions can repeat the
        # complete URL too, so log only the endpoint and exception class.
        parsed = urllib.parse.urlsplit(url)
        endpoint = urllib.parse.urlunsplit((
            parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""
        ))
        print(f"collector fetch failed: {endpoint}: {type(exc).__name__}",
              file=sys.stderr, flush=True)
        return None


def _balance_ring(
    cfg: dict,
    *,
    vid: str,
    label: str,
    accent: str,
    remaining: float | None,
    currency: str,
) -> dict[str, Any]:
    ring: dict[str, Any] = {
        "id": f"{vid}-balance",
        "label": label,
        "vendor": vid,
        "kind": "balance",
        "usedPercent": None,
        "remaining": round(remaining, 2) if remaining is not None else None,
        "currency": currency,
        "accent": accent,
    }
    full = (cfg.get("balanceFull") or {}).get(vid)
    if remaining is not None and isinstance(full, (int, float)) and full > 0:
        remaining_pct = clamp_pct(remaining / full * 100.0)
        ring["remainingPercent"] = remaining_pct
        ring["usedPercent"] = clamp_pct(100 - remaining / full * 100.0)
        ring["usedValue"] = round(max(0.0, float(full) - remaining), 2)
        ring["totalValue"] = round(float(full), 2)
        ring["valueUnit"] = currency
    else:
        ring["remainingPercent"] = None
        if remaining is None:
            ring["status"] = "unknown"
    return ring


def _deepseek(cfg: dict) -> list[dict[str, Any]]:
    key = sources.vendor_key(cfg, "deepseek", "DEEPSEEK_API_KEY")
    if not key:
        return []
    data = _get_json("https://api.deepseek.com/user/balance", key)
    if not data:
        return []
    remaining = None
    for info in data.get("balance_infos", []):
        if info.get("currency") == "CNY":
            remaining = _first_number(info, "total_balance")
            if remaining is not None:
                break
    if remaining is None:
        try:
            remaining = _first_number(data.get("balance_infos", [{}])[0], "total_balance")
        except (IndexError, KeyError, TypeError):
            remaining = None
    if remaining is None:
        # A subscription key may return rolling windows instead of a balance.
        windows = _credit_limit_windows(
            data.get("data", data), vid="deepseek", label="DeepSeek", accent="teal"
        )
        if windows:
            return windows
    return [_balance_ring(cfg, vid="deepseek", label="DeepSeek", accent="teal",
                          remaining=remaining, currency="CNY")]


def _moonshot(cfg: dict) -> list[dict[str, Any]]:
    key = sources.vendor_key(cfg, "moonshot", "MOONSHOT_API_KEY")
    if not key:
        return []
    data = _get_json("https://api.moonshot.cn/v1/users/me/balance", key)
    if not data:
        return []
    body = data.get("data", data)
    remaining = _first_number(body, "available_balance", "balance", "total_balance")
    if remaining is None:
        windows = _credit_limit_windows(body, vid="moonshot", label="Kimi", accent="purple")
        if windows:
            return windows
    return [_balance_ring(cfg, vid="moonshot", label="Kimi", accent="purple",
                          remaining=remaining, currency="CNY")]


def _zhipu(cfg: dict) -> list[dict[str, Any]]:
    key = sources.vendor_key(cfg, "zhipu", "ZHIPU_API_KEY")
    if not key:
        return []
    data = _get_json("https://open.bigmodel.cn/api/monitor/usage/quota/limit", key)
    if not data:
        return []
    body = data.get("data", data) if isinstance(data, dict) else {}
    # Coding-plan / subscription keys return rolling rate-limit windows, not a
    # prepaid CNY balance. Render those as window rings like Codex.
    windows = _credit_limit_windows(body, vid="zhipu", label="GLM", accent="red")
    if windows:
        return windows
    # Fall back to a prepaid balance shape for pay-as-you-go keys.
    remaining = _first_number(body, "balance", "remaining_amount", "available_balance", "total_balance")
    return [_balance_ring(cfg, vid="zhipu", label="GLM", accent="red",
                          remaining=remaining, currency="CNY")]


# Zhipu/GLM report each window as a CREDIT_LIMIT entry with a time unit code and
# a count. Map the common codes to minutes; fall back to the reset horizon.
_CREDIT_UNIT_MINUTES = {1: 1, 2: 60, 3: 60, 4: 1440, 5: 43200, 6: 10080}


def _credit_limit_windows(
    body: dict[str, Any], *, vid: str, label: str, accent: str
) -> list[dict[str, Any]]:
    """Parse a `limits` array of rolling usage windows into window rings.

    Recognizes the shape used by GLM's quota/limit endpoint: each entry carries
    `usage` (window cap), `remaining`, `nextResetTime` (epoch ms) and a
    `unit`/`number` window size. Returns [] when the shape is absent so callers
    can fall back to a balance reading.
    """
    if not isinstance(body, dict):
        return []
    limits = body.get("limits")
    if not isinstance(limits, list) or not limits:
        return []
    rings: list[dict[str, Any]] = []
    now = int(time.time())
    for entry in limits:
        if not isinstance(entry, dict):
            continue
        cap = _first_number(entry, "usage", "limit", "total")
        remaining = _first_number(entry, "remaining", "remaining_amount")
        if cap is None or remaining is None or cap <= 0:
            continue
        used = max(0.0, cap - remaining)
        reset_ms = entry.get("nextResetTime") or entry.get("next_reset_time")
        resets_at = int(reset_ms) // 1000 if isinstance(reset_ms, (int, float)) else None
        unit = entry.get("unit")
        number = entry.get("number") or 1
        if isinstance(unit, int) and unit in _CREDIT_UNIT_MINUTES:
            window_mins = int(_CREDIT_UNIT_MINUTES[unit] * number)
        elif resets_at:
            window_mins = max(1, round((resets_at - now) / 60))
        else:
            window_mins = 300
        if window_mins <= 300:
            rid, suffix, ring_accent = f"{vid}-5h", "5h", accent
        elif window_mins >= 10080:
            rid, suffix, ring_accent = f"{vid}-week", "week", "indigo"
        else:
            rid, suffix, ring_accent = f"{vid}-w{unit}-{number}", f"{number}u{unit}", accent
        rings.append({
            "id": rid,
            "label": f"{label} {suffix}",
            "vendor": vid,
            "kind": "window",
            "usedPercent": clamp_pct(used / cap * 100.0),
            "usedValue": int(used),
            "totalValue": int(cap),
            "valueUnit": "requests",
            "resetsAt": resets_at,
            "windowMins": window_mins,
            "accent": ring_accent,
        })
    return rings


def _first_number(obj: dict[str, Any], *names: str) -> float | None:
    """Return the first field in `names` that parses as a number, else None."""
    if not isinstance(obj, dict):
        return None
    for name in names:
        try:
            return float(obj[name])
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _minimax(cfg: dict) -> list[dict[str, Any]]:
    key = sources.vendor_key(cfg, "minimax", "MINIMAX_API_KEY")
    if not key:
        return []
    data = _get_json(
        "https://api.minimaxi.com/v1/api/openplatform/coding_plan/remains", key
    )
    if not data:
        return []
    return _minimax_rings(data)


def _minimax_rings(data: dict[str, Any]) -> list[dict[str, Any]]:
    models = data.get("model_remains") or []
    general = next((m for m in models if m.get("model_name") == "general"), None)
    # Fall back to the first reported model when a plan exposes no "general" pool.
    if general is None:
        general = models[0] if models else None
    if general is None:
        return []
    interval_used = int(general.get("current_interval_usage_count", 0))
    interval_total = int(general.get("current_interval_total_count", 0))
    weekly_used = int(general.get("current_weekly_usage_count", 0))
    weekly_total = int(general.get("current_weekly_total_count", 0))
    interval_pct = clamp_pct(100 - int(general.get("current_interval_remaining_percent", 0)))
    weekly_pct = clamp_pct(100 - int(general.get("current_weekly_remaining_percent", 0)))
    return [
        {
            "id": "minimax-5h",
            "label": "MiniMax 5h",
            "vendor": "minimax",
            "kind": "window",
            "usedPercent": interval_pct,
            "usedValue": interval_used if interval_total > 0 else interval_pct,
            "totalValue": interval_total if interval_total > 0 else 100,
            "valueUnit": "requests" if interval_total > 0 else "percent",
            "resetsAt": int(general.get("end_time", 0)) // 1000,
            "windowMins": 300,
            "accent": "orange",
        },
        {
            "id": "minimax-week",
            "label": "MiniMax week",
            "vendor": "minimax",
            "kind": "window",
            "usedPercent": weekly_pct,
            "usedValue": weekly_used if weekly_total > 0 else weekly_pct,
            "totalValue": weekly_total if weekly_total > 0 else 100,
            "valueUnit": "requests" if weekly_total > 0 else "percent",
            "resetsAt": int(general.get("weekly_end_time", 0)) // 1000,
            "windowMins": 10080,
            "accent": "red",
        },
    ]


def _codex_window_ring(
    window: dict[str, Any],
    fallback_id: str,
    fallback_label: str,
    fallback_accent: str,
) -> dict[str, Any]:
    """Build one Codex ring, identifying it by its real window length.

    Codex Pro plans expose only a weekly window in ``primary_window``; the
    slot in the response does not decide whether a window is 5-hour or weekly.
    """
    seconds = 0
    try:
        seconds = int(window.get("limit_window_seconds") or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds >= 6 * 24 * 3600:
        ring_id, label, accent = "codex-week", "Codex week", "indigo"
    elif 0 < seconds <= 6 * 3600:
        ring_id, label, accent = "codex-5h", "Codex 5h", "blue"
    else:
        ring_id, label, accent = fallback_id, fallback_label, fallback_accent
    mins = round(seconds / 60) if seconds else (300 if ring_id == "codex-5h" else 10080)
    used = clamp_pct(int(window.get("used_percent", 0)))
    return {
        "id": ring_id,
        "label": label,
        "vendor": "codex",
        "kind": "window",
        "usedPercent": used,
        "usedValue": used,
        "totalValue": 100,
        "valueUnit": "percent",
        "resetsAt": window.get("reset_at"),
        "windowMins": mins,
        "accent": accent,
    }


def _codex_rings(data: dict[str, Any]) -> list[dict[str, Any]]:
    rl = data.get("rate_limit", {})
    rings = []
    seen: set[str] = set()
    for fallback_id, fallback_label, fallback_accent, key in (
        ("codex-5h", "Codex 5h", "blue", "primary_window"),
        ("codex-week", "Codex week", "indigo", "secondary_window"),
    ):
        window = rl.get(key)
        if not isinstance(window, dict) or not window:
            continue
        ring = _codex_window_ring(window, fallback_id, fallback_label, fallback_accent)
        if ring["id"] in seen:
            continue
        seen.add(ring["id"])
        rings.append(ring)
    return rings


def _xiaomi(cfg: dict) -> list[dict[str, Any]]:
    key = sources.vendor_key(cfg, "xiaomi", "XIAOMI_API_KEY")
    # No confirmed public balance route; only show when explicitly configured.
    if not key:
        return []
    return []


def _codex(cfg: dict) -> list[dict[str, Any]]:
    token, account = sources.codex_chatgpt_token()
    if not token:
        return []
    data = _get_json(
        "https://chatgpt.com/backend-api/wham/usage",
        token,
        {"ChatGPT-Account-Id": account or ""},
    )
    if not data:
        return []
    return _codex_rings(data)


def _openai(cfg: dict) -> list[dict[str, Any]]:
    key = sources.vendor_key(cfg, "openai", "OPENAI_ADMIN_KEY")
    budget = float(cfg.get("budgetUsd", {}).get("openai", 20.0))
    if not key:
        return []
    start = int(datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0).timestamp())
    url = f"https://api.openai.com/v1/organization/costs?start_time={start}&bucket_width=1d&limit=31"
    payload = _get_json(url, key) or {}
    spent = 0.0
    for bucket in payload.get("data", []):
        for result in bucket.get("results", []):
            amt = result.get("amount", {})
            if amt.get("currency") == "usd":
                try:
                    spent += float(amt.get("value", 0.0))
                except (TypeError, ValueError):
                    pass
    return [
        {
            "id": "openai-api",
            "label": "OpenAI API",
            "vendor": "openai",
            "kind": "budget",
            "usedPercent": clamp_pct(spent / budget * 100.0 if budget else None),
            "remainingPercent": clamp_pct((budget - spent) / budget * 100.0 if budget else None),
            "spentUsd": round(spent, 2),
            "budgetUsd": budget,
            "usedValue": round(spent, 2),
            "totalValue": round(budget, 2),
            "valueUnit": "USD",
            "resetsAt": _month_end_epoch(),
            "windowMins": 43200,
            "accent": "green",
        }
    ]


def _openrouter(cfg: dict) -> list[dict[str, Any]]:
    """Read the key’s own USD cap, never the account balance or lifetime usage."""
    key = sources.vendor_key(cfg, "openrouter", "OPENROUTER_API_KEY")
    if not key:
        return []
    response = _get_json("https://openrouter.ai/api/v1/key", key)
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict):
        return []
    if "limit" in data and data["limit"] is None:
        status = _status_ring("openrouter", "quota_unavailable")
        status["statusDetail"] = "No spending limit set on this key"
        return [status]
    limit, remaining = data.get("limit"), data.get("limit_remaining")
    if not all(type(n) in (int, float) and math.isfinite(n) for n in (limit, remaining)):
        return []
    if limit <= 0 or remaining > limit:
        return []
    # A key can reset periodically. Lifetime usage can span earlier periods.
    used = round(limit - remaining, 8)
    pct = clamp_pct(used / limit * 100)
    if remaining > 0:
        pct = min(pct, 99)  # Rounding must not trigger an exhaustion alert.
    return [{
        "id": "openrouter-key", "label": "OpenRouter key", "vendor": "openrouter",
        "kind": "budget", "accent": "indigo", "valueUnit": "USD",
        "usedValue": used, "totalValue": limit, "usedPercent": pct,
        "spentUsd": used, "budgetUsd": limit, "remaining": remaining, "currency": "USD",
    }]


def _anthropic(cfg: dict) -> list[dict[str, Any]]:
    # Requires an org Admin key (Usage & Cost API); hide until configured.
    key = sources.vendor_key(cfg, "anthropic", "ANTHROPIC_ADMIN_KEY")
    if not key:
        return []
    return []


# Jina's shared token pool (Embeddings/Reranker/Reader/Search) is queried
# through the dashboard key endpoint. The host is overridable for users behind a
# mirror or proxy. Default to the mainland (.cn) dashboard mirror, matching the
# r.jinaai.cn / s.jinaai.cn service family; set hosts.jina (or
# JINA_DASHBOARD_HOST) to "embeddings-dashboard-api.jina.ai" for the intl host.
_JINA_DASHBOARD_HOST_DEFAULT = "embeddings-dashboard-api.jinaai.cn"


def _jina(cfg: dict) -> list[dict[str, Any]]:
    key = sources.vendor_key(cfg, "jina", "JINA_API_KEY")
    if not key:
        return []
    host = ((cfg.get("hosts") or {}).get("jina")
            or os.environ.get("JINA_DASHBOARD_HOST")
            or _JINA_DASHBOARD_HOST_DEFAULT)
    # The dashboard passes the key as a query parameter, not a bearer header.
    url = f"https://{host}/api/v1/api_key/user?api_key={urllib.parse.quote(key, safe='')}"
    data = _get_json(url, key)
    if not isinstance(data, dict):
        return []
    wallet = data.get("wallet") if isinstance(data.get("wallet"), dict) else data
    remaining = _first_number(wallet, "total_balance", "trial_balance", "balance", "remaining_tokens")
    total = _first_number(wallet, "total_amount", "total_tokens", "quota")
    if remaining is None:
        return []
    ring: dict[str, Any] = {
        "id": "jina-balance",
        "label": "Jina",
        "vendor": "jina",
        "kind": "balance",
        "usedPercent": None,
        "remaining": round(remaining, 2),
        "currency": "tokens",
        "accent": "teal",
    }
    if total is not None and total > 0:
        used = max(0.0, total - remaining)
        ring["usedPercent"] = clamp_pct(used / total * 100.0)
        ring["remainingPercent"] = clamp_pct(remaining / total * 100.0)
        ring["usedValue"] = round(used, 2)
        ring["totalValue"] = round(total, 2)
        ring["valueUnit"] = "tokens"
    else:
        ring["remainingPercent"] = None
    return [ring]


def _month_end_epoch() -> int:
    now = datetime.now(timezone.utc)
    nxt = now.replace(year=now.year + 1, month=1, day=1) if now.month == 12 else now.replace(month=now.month + 1, day=1)
    return int(nxt.timestamp())


_COLLECTORS = {
    "mock": _mock,
    "codex": _codex,
    "openai": _openai,
    "openrouter": _openrouter,
    "anthropic": _anthropic,
    "deepseek": _deepseek,
    "moonshot": _moonshot,
    "zhipu": _zhipu,
    "minimax": _minimax,
    "xiaomi": _xiaomi,
    "jina": _jina,
}

_STATUS_META = {
    "codex": ("ChatGPT / Codex", "blue"),
    "minimax": ("MiniMax Coding Plan", "orange"),
    "deepseek": ("DeepSeek", "teal"),
    "openai": ("OpenAI API", "green"),
    "openrouter": ("OpenRouter key", "indigo"),
    "anthropic": ("Claude API", "orange"),
    "moonshot": ("Kimi / Moonshot", "purple"),
    "zhipu": ("GLM / Zhipu", "red"),
    "xiaomi": ("Xiaomi MiMo", "orange"),
    "jina": ("Jina AI", "teal"),
}

def _status_ring(vendor: str, status: str) -> dict[str, Any]:
    label, _accent = _STATUS_META[vendor]
    detail = {
        "not_connected": "Connect an account or add a credential",
        "quota_unavailable": "Connected, but live quota is unavailable",
        "quota_unsupported": "Live quota not supported for this provider yet",
    }[status]
    return {
        "id": f"{vendor}-status",
        "label": label,
        "vendor": vendor,
        "kind": "status",
        "usedPercent": None,
        "usedValue": None,
        "totalValue": None,
        "valueUnit": None,
        "status": status,
        "statusDetail": detail,
        "accent": "gray",
    }


def collect(cfg: dict) -> list[dict[str, Any]]:
    """Fetch tracked providers concurrently; mock-only remains offline."""
    collector_names = list(cfg.get("collectors", ["mock"]))
    cancelled = config_mod.cancelled_vendors(cfg)
    active = {
        name for name in _STATUS_META
        if collector_names != ["mock"]
        and name not in cancelled
        and sources.has_vendor_credential(cfg, name)
    }
    for name in _STATUS_META:
        if name in active and name not in collector_names:
            collector_names.append(name)
    jobs = [
        (name, _COLLECTORS[name])
        for name in collector_names
        if name in _COLLECTORS and (name == "mock" or name in active)
    ]
    # Providers are independent HTTPS endpoints; fetch them concurrently so
    # one slow provider (up to the 20s fetch timeout) does not stretch a
    # refresh by the sum of every provider's timeout.
    workers = min(len(jobs), 8) or 1
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(
            pool.map(lambda job: _run_collector(job[0], job[1], cfg), jobs)
        )

    rings: list[dict[str, Any]] = []
    for (name, _fn), collected in zip(jobs, results):
        if collected:
            rings.extend(collected)
        # A connected provider stays visible when quota lookup fails.
        # Status rows are not percentages and do not trigger quota alerts.
        elif name in active:
            if name in config_mod.UNSUPPORTED_QUOTA:
                status = "quota_unsupported"
            else:
                status = "quota_unavailable"
            rings.append(_status_ring(name, status))
    # A cancelled vendor stays hidden even when its collector still reports it.
    rings = [r for r in rings if r.get("vendor") not in cancelled]
    rings.sort(key=config_mod.ring_sort_key(cfg))
    return rings


def _run_collector(
    name: str,
    fn: Callable[[dict], list[dict[str, Any]]],
    cfg: dict,
) -> list[dict[str, Any]]:
    """Run one provider collector, isolating its failure to that provider.

    A raising collector must not fail the whole /status response; the cause
    is logged and the provider degrades to its unavailable status ring.
    """
    try:
        return [
            ring for ring in fn(cfg)
            if not (
                ring.get("status") == "unknown"
                and ring.get("usedPercent") is None
                and ring.get("remaining") is None
            )
        ]
    except Exception as exc:  # noqa: BLE001 - isolation is the point
        print(f"collector {name} failed: {type(exc).__name__}",
              file=sys.stderr, flush=True)
        return []
