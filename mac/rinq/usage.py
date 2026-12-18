"""Incrementally aggregate local coding-agent token usage.

Only token counters and source metadata are retained. Prompt text, assistant
responses, tool arguments, and tool output are never stored by Rinq.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import HOME, ensure_dirs, load_config

USAGE_DB_PATH = HOME / "usage.sqlite3"
DEFAULT_SCAN_DAYS = 7
MAX_SCAN_DAYS = 31
MONTHLY_INDEX_VERSION = 1
_LOCK = threading.Lock()


@dataclass(frozen=True)
class UsageSource:
    """A discovered local log root and its parser type."""

    adapter: str
    root: Path


def discover_sources(extra_sources: list[dict[str, str]] | None = None) -> list[UsageSource]:
    """Return standard, user-independent coding-agent log locations."""
    home = Path.home()
    codex_home = _env_path("CODEX_HOME", home / ".codex")
    trae_home = _env_path("TRAE_HOME", home / ".trae")
    traecli_home = _env_path("TRAECLI_HOME", trae_home / "cli")
    claude_home = _env_path("CLAUDE_CONFIG_DIR", home / ".claude")
    zcode_home = _env_path("ZCODE_HOME", home / ".zcode")
    omp_agent_home = _env_path("PI_CODING_AGENT_DIR", home / ".omp" / "agent")
    pi_agent_home = _env_path("PI_AGENT_DIR", home / ".pi" / "agent")
    candidates = [
        UsageSource("codex", codex_home / "sessions"),
        UsageSource("traex", traecli_home / "sessions"),
        UsageSource("claude_code", claude_home / "projects"),
        UsageSource("zcode", zcode_home / "cli" / "log"),
        UsageSource("omp", omp_agent_home / "sessions"),
        UsageSource("pi", pi_agent_home / "sessions"),
    ]
    for extra in extra_sources or []:
        if not isinstance(extra, dict):
            continue
        adapter = extra.get("adapter", "")
        path = extra.get("path", "")
        if adapter in {"codex", "traex", "claude_code", "zcode", "omp", "pi"} and path:
            candidates.append(UsageSource(adapter, Path(path).expanduser()))
    seen = set()
    result = []
    for source in candidates:
        resolved = source.root.expanduser()
        key = (source.adapter, str(resolved))
        if resolved.is_dir() and key not in seen:
            seen.add(key)
            result.append(UsageSource(source.adapter, resolved))
    return result


def build_usage_summary(now: datetime | None = None) -> dict[str, Any]:
    """Refresh the index and return current-month and recent usage."""
    today = (now or datetime.now()).astimezone().date()
    cfg = load_config()
    usage_cfg = cfg.get("usage")
    usage_cfg = usage_cfg if isinstance(usage_cfg, dict) else {}
    try:
        lookback_days = max(1, min(MAX_SCAN_DAYS, int(usage_cfg.get("lookbackDays", DEFAULT_SCAN_DAYS))))
    except (TypeError, ValueError):
        lookback_days = DEFAULT_SCAN_DAYS
    extra_sources = usage_cfg.get("extraSources")
    extra_sources = extra_sources if isinstance(extra_sources, list) else []
    first_day = today - timedelta(days=lookback_days - 1)
    month_start = today.replace(day=1)
    index_start = today - timedelta(days=MAX_SCAN_DAYS - 1)
    first_date, month_date, end_date = first_day.isoformat(), month_start.isoformat(), today.isoformat()
    with _LOCK:
        ensure_dirs()
        with sqlite3.connect(USAGE_DB_PATH) as db:
            _ensure_schema(db)
            sources = discover_sources(extra_sources)
            # Older indexes advanced file offsets past events outside the short lookback.
            backfill = db.execute("PRAGMA user_version").fetchone()[0] < MONTHLY_INDEX_VERSION
            for source in sources:
                _scan_source(db, source, index_start, backfill)
            db.execute("DELETE FROM usage_events WHERE local_date < ?", (index_start.isoformat(),))
            if backfill:
                db.execute(f"PRAGMA user_version = {MONTHLY_INDEX_VERSION}")
            db.commit()
            native_rows = _event_rows(db, min(first_day, month_start))
        recent_rows = [row for row in native_rows if first_date <= row["date"] <= end_date]
        month_rows = [row for row in native_rows if month_date <= row["date"] <= end_date]
        recent_rows += _cc_switch_rows(first_day, today, recent_rows)
        month_rows += _cc_switch_rows(month_start, today, month_rows)
        summary = _summarize(recent_rows, sources, today, first_day, lookback_days)
        month_totals = _totals()
        for row in month_rows:
            _add(month_totals, row)
        summary["month"] = {"startDate": month_date, "endDate": end_date, **month_totals}
        return summary


def _env_path(name: str, fallback: Path) -> Path:
    """Resolve a path environment variable while treating an empty value as unset."""
    value = os.environ.get(name)
    return Path(value).expanduser() if value else fallback


def _ensure_schema(db: sqlite3.Connection) -> None:
    """Create the private usage index if needed."""
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS usage_files (
            path TEXT PRIMARY KEY, adapter TEXT NOT NULL, inode INTEGER NOT NULL,
            offset INTEGER NOT NULL, modified_ns INTEGER NOT NULL,
            app TEXT NOT NULL, provider TEXT, model TEXT
        );
        CREATE TABLE IF NOT EXISTS usage_events (
            path TEXT NOT NULL, byte_offset INTEGER NOT NULL, occurred_at INTEGER NOT NULL,
            local_date TEXT NOT NULL, app TEXT NOT NULL, provider TEXT, model TEXT,
            input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
            cached_input_tokens INTEGER NOT NULL, cache_write_input_tokens INTEGER NOT NULL,
            reasoning_output_tokens INTEGER NOT NULL, event_key TEXT,
            PRIMARY KEY (path, byte_offset)
        );
        """
    )
    columns = {row[1] for row in db.execute("PRAGMA table_info(usage_events)")}
    if "event_key" not in columns:
        db.execute("ALTER TABLE usage_events ADD COLUMN event_key TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_usage_events_date ON usage_events(local_date)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_usage_events_event_key ON usage_events(event_key)")


def _scan_source(
    db: sqlite3.Connection, source: UsageSource, first_day: date, backfill: bool
) -> None:
    """Scan new bytes from recent JSONL files under one source root."""
    cutoff = datetime.combine(first_day, time.min).timestamp() - 86400
    for path in source.root.rglob("*.jsonl"):
        try:
            stat = path.stat()
        except OSError:
            continue
        cursor = db.execute(
            "SELECT inode,offset,modified_ns,app,provider,model FROM usage_files WHERE path=?",
            (str(path),),
        ).fetchone()
        if cursor is None and stat.st_mtime < cutoff:
            continue
        offset = int(cursor[1]) if cursor else 0
        app = str(cursor[3]) if cursor else _default_app(source.adapter)
        provider = cursor[4] if cursor else None
        model = cursor[5] if cursor else None
        if cursor and (int(cursor[0]) != stat.st_ino or stat.st_size < offset):
            db.execute("DELETE FROM usage_events WHERE path=?", (str(path),))
            offset = 0
        rescan = backfill and stat.st_mtime >= cutoff
        if cursor and not rescan and stat.st_size == offset and int(cursor[2]) == stat.st_mtime_ns:
            continue
        if rescan:
            offset, app, provider, model = 0, _default_app(source.adapter), None, None
        offset, app, provider, model = _scan_file(
            db, source.adapter, path, offset, app, provider, model, first_day
        )
        db.execute(
            """INSERT INTO usage_files(path,adapter,inode,offset,modified_ns,app,provider,model)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET adapter=excluded.adapter,inode=excluded.inode,
               offset=excluded.offset,modified_ns=excluded.modified_ns,app=excluded.app,
               provider=excluded.provider,model=excluded.model""",
            (str(path), source.adapter, stat.st_ino, offset, stat.st_mtime_ns, app, provider, model),
        )


def _scan_file(
    db: sqlite3.Connection, adapter: str, path: Path, offset: int, app: str,
    provider: str | None, model: str | None, first_day: date
) -> tuple[int, str, str | None, str | None]:
    """Read one JSONL file from offset and index token events only."""
    first_date = first_day.isoformat()
    with path.open("rb") as stream:
        stream.seek(offset)
        committed_offset = offset
        while True:
            line_offset = stream.tell()
            line = stream.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                # The active agent may still be writing this JSON object. Leave
                # it for the next refresh instead of advancing past partial data.
                break
            committed_offset = stream.tell()
            if b"session_meta" in line[:600]:
                obj = _json(line)
                if obj and obj.get("type") == "session_meta":
                    app, provider = _session_identity(adapter, obj.get("payload", {}))
                    continue
            if b"turn_context" in line[:500]:
                obj = _json(line)
                if obj and obj.get("type") == "turn_context":
                    payload = obj.get("payload", {})
                    model = payload.get("model") or model
                    provider = payload.get("model_provider") or provider
                    continue
            event = _token_event(adapter, line, app, provider, model, None)
            if event is None or event[1] < first_date:
                continue
            db.execute(
                """INSERT INTO usage_events(
                    path,byte_offset,occurred_at,local_date,app,provider,model,
                    input_tokens,output_tokens,cached_input_tokens,
                    cache_write_input_tokens,reasoning_output_tokens,event_key
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(path,byte_offset) DO UPDATE SET local_date=excluded.local_date""",
                (str(path), line_offset, *event),
            )
        return committed_offset, app, provider, model


def _token_event(
    adapter: str, line: bytes, app: str, provider: str | None,
    current_model: str | None, local_tz: Any
) -> tuple[Any, ...] | None:
    """Parse one top-level token event from supported local coding agents."""
    obj = None
    usage = None
    model = current_model
    event_key = None
    timestamp_value = None
    if adapter == "zcode" and b"model.sdk." in line and b"completed" in line:
        obj = _json(line)
        context = obj.get("context", {}) if obj else {}
        usage = context.get("usage") if isinstance(context, dict) else None
        model = context.get("modelId") or context.get("model") or model
        provider = context.get("providerId") or provider
    elif adapter in {"omp", "pi"} and b'"usage"' in line:
        obj = _json(line)
        message = obj.get("message", {}) if obj else {}
        entry_id = obj.get("id") if obj else None
        if (
            obj and obj.get("type") == "message"
            and isinstance(message, dict) and message.get("role") == "assistant"
        ):
            usage = message.get("usage")
            message_model = message.get("model")
            message_provider = message.get("provider")
            model = message_model if isinstance(message_model, str) and message_model else model
            provider = message_provider if isinstance(message_provider, str) and message_provider else provider
            timestamp_value = message.get("timestamp")
            if adapter == "omp":
                if not isinstance(entry_id, str) or not entry_id:
                    return None
                event_key = f"omp:{entry_id}:{obj.get('timestamp', '')}"
            elif isinstance(entry_id, str) and entry_id:
                event_key = f"pi:{entry_id}:{obj.get('timestamp', '')}"
    elif adapter in {"codex", "traex"} and b"token_count" in line:
        obj = _json(line)
        payload = obj.get("payload", {}) if obj else {}
        if obj and obj.get("type") == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info", {})
            usage = info.get("last_token_usage")
            context = payload.get("context", {})
            model = context.get("model") or model
            provider = context.get("modelProviderId") or provider
    elif adapter == "claude_code" and b"assistant" in line and b"usage" in line:
        obj = _json(line)
        message = obj.get("message", {}) if obj else {}
        if obj and obj.get("type") == "assistant":
            usage = message.get("usage")
            model = message.get("model") or model
    if not obj or not isinstance(usage, dict) or not usage:
        return None
    occurred_at = _timestamp(timestamp_value) or _timestamp(obj.get("timestamp"))
    if occurred_at is None:
        return None
    local_date = datetime.fromtimestamp(occurred_at, local_tz).date().isoformat()
    return (
        occurred_at, local_date, app, provider, model,
        _usage_number(usage, "input_tokens", "inputTokens", "input"),
        _usage_number(usage, "output_tokens", "outputTokens", "output"),
        _usage_number(
            usage, "cached_input_tokens", "cache_read_input_tokens", "cachedInputTokens",
            "cacheReadTokens", "cacheRead"
        ),
        _usage_number(
            usage, "cache_write_input_tokens", "cache_creation_input_tokens",
            "cacheWriteInputTokens", "cacheCreationInputTokens", "cacheWriteTokens", "cacheWrite"
        ),
        _usage_number(usage, "reasoning_output_tokens", "reasoningTokens"), event_key,
    )


def _usage_number(usage: dict[str, Any], *names: str) -> int:
    for name in names:
        value = usage.get(name)
        if value is None:
            continue
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError, OverflowError):
            continue
    return 0
def _json(line: bytes) -> dict[str, Any] | None:
    """Decode an external JSONL line, returning None for malformed input."""
    try:
        value = json.loads(line)
        return value if isinstance(value, dict) else None
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _timestamp(value: Any) -> int | None:
    """Convert an ISO-8601 or Unix timestamp to epoch seconds."""
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value >= 10_000_000_000 else value
        return int(seconds)
    if not isinstance(value, str):
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _default_app(adapter: str) -> str:
    """Return the default product label for a log adapter."""
    return {
        "codex": "Codex CLI", "traex": "TraeX", "claude_code": "Claude Code",
        "zcode": "ZCode", "omp": "OMP", "pi": "Pi",
    }[adapter]


def _session_identity(adapter: str, payload: dict[str, Any]) -> tuple[str, str | None]:
    """Map portable session metadata to a human-facing local client."""
    provider = payload.get("model_provider")
    if adapter == "traex":
        return "TraeX", provider
    if adapter == "claude_code":
        return "Claude Code", provider or "anthropic"
    if adapter == "zcode":
        return "ZCode", provider or "zai"
    if adapter == "pi":
        return "Pi", provider
    originator = str(payload.get("originator", "")).lower()
    source = payload.get("source")
    if "desktop" in originator:
        return "Codex Desktop", provider or "openai"
    if source == "vscode":
        return "Codex IDE", provider or "openai"
    return "Codex CLI", provider or "openai"


def _event_rows(db: sqlite3.Connection, first_day: date) -> list[dict[str, Any]]:
    """Load indexed native events inside the rolling window."""
    columns = [
        "occurredAt", "date", "app", "provider", "model",
        "inputTokens", "outputTokens", "cachedInputTokens",
        "cacheWriteInputTokens", "reasoningOutputTokens",
    ]
    rows = db.execute(
        """SELECT occurred_at,local_date,app,provider,model,input_tokens,output_tokens,
                  cached_input_tokens,cache_write_input_tokens,reasoning_output_tokens
           FROM usage_events AS event
           WHERE local_date >= ? AND (event_key IS NULL OR NOT EXISTS (
               SELECT 1 FROM usage_events AS earlier
               WHERE earlier.event_key = event.event_key AND earlier.rowid < event.rowid
           ))""",
        (first_day.isoformat(),),
    ).fetchall()
    return [dict(zip(columns, row)) for row in rows]


def _cc_switch_rows(
    first_day: date, last_day: date, native_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Read unique cc-switch proxy calls, excluding imported/native duplicates."""
    db_path = _env_path("RINQ_CCSWITCH_DB", Path.home() / ".cc-switch" / "cc-switch.db")
    if not db_path.exists():
        return []
    native_apps = {row["app"] for row in native_rows}
    native_types: set[str] = set()
    if any(app.startswith("Codex") or app == "TraeX" for app in native_apps):
        native_types.add("codex")
    if "Claude Code" in native_apps:
        native_types.add("claude")
    cutoff = int(datetime.combine(first_day, time.min).timestamp())
    end = int(datetime.combine(last_day + timedelta(days=1), time.min).timestamp())
    try:
        with sqlite3.connect(db_path) as db:
            rows = db.execute(
                """SELECT created_at,app_type,provider_id,model,input_tokens,output_tokens,
                          cache_read_tokens,cache_creation_tokens,data_source
                   FROM proxy_request_logs WHERE created_at >= ? AND created_at < ?""",
                (cutoff, end),
            ).fetchall()
    except sqlite3.Error:
        return []
    result = []
    labels = {"codex": "Codex (cc-switch)", "claude": "Claude Code (cc-switch)",
              "gemini": "Gemini CLI", "opencode": "OpenCode"}
    for created, app_type, provider, model, inp, out, cache_read, cache_write, data_source in rows:
        if data_source != "proxy" or app_type in native_types:
            continue
        result.append({
            "occurredAt": int(created),
            "date": datetime.fromtimestamp(created).date().isoformat(),
            "app": labels.get(app_type, f"cc-switch / {app_type}"),
            "provider": provider, "model": model,
            "inputTokens": int(inp or 0), "outputTokens": int(out or 0),
            "cachedInputTokens": int(cache_read or 0),
            "cacheWriteInputTokens": int(cache_write or 0),
            "reasoningOutputTokens": 0,
        })
    return result


def _summarize(
    rows: list[dict[str, Any]], sources: Iterable[UsageSource], today: date,
    first_day: date, lookback_days: int
) -> dict[str, Any]:
    """Aggregate recent events into today, configured lookback, daily, and app views."""
    days = [(first_day + timedelta(days=i)).isoformat() for i in range(lookback_days)]
    by_day = {day: _totals() for day in days}
    by_app: dict[str, dict[str, Any]] = {}
    today_totals = _totals()
    week_totals = _totals()
    for row in rows:
        if row["date"] not in by_day:
            continue
        _add(by_day[row["date"]], row)
        _add(week_totals, row)
        app_totals = by_app.setdefault(row["app"], {"app": row["app"], **_totals()})
        _add(app_totals, row)
        if row["date"] == today.isoformat():
            _add(today_totals, row)
    source_status = []
    for source in sources:
        source_status.append({"adapter": source.adapter, "available": True})
    cc_path = _env_path("RINQ_CCSWITCH_DB", Path.home() / ".cc-switch" / "cc-switch.db")
    if cc_path.exists():
        source_status.append({"adapter": "cc_switch", "available": True})
    return {
        "version": 1,
        "updatedAt": int(datetime.now(tz=timezone.utc).timestamp()),
        "today": {"date": today.isoformat(), **today_totals},
        "week": {"startDate": first_day.isoformat(), "endDate": today.isoformat(), **week_totals},
        "daily": [{"date": day, **by_day[day]} for day in days],
        "apps": sorted(by_app.values(), key=lambda item: item["totalTokens"], reverse=True),
        "sources": source_status,
    }


def _totals() -> dict[str, int]:
    """Return an empty token total record."""
    return {"inputTokens": 0, "outputTokens": 0, "cachedInputTokens": 0,
            "cacheWriteInputTokens": 0, "reasoningOutputTokens": 0,
            "totalTokens": 0, "requests": 0}


def _add(total: dict[str, Any], row: dict[str, Any]) -> None:
    """Add one normalized usage event to an aggregate."""
    for key in ("inputTokens", "outputTokens", "cachedInputTokens",
                "cacheWriteInputTokens", "reasoningOutputTokens"):
        total[key] += int(row.get(key, 0) or 0)
    total["totalTokens"] += int(row.get("inputTokens", 0) or 0) + int(row.get("outputTokens", 0) or 0)
    total["requests"] += 1
