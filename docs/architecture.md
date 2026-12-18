# Rinq architecture

Rinq has a macOS daemon and menu-bar client, plus independent iOS/watchOS
clients. Provider quotas and local agent usage remain separate data sources.

```text
Provider HTTPS APIs ── concurrent collectors ── /status ── quota rows + alerts
Local JSONL counters ── incremental SQLite ──── /usage ─── daily usage views

iOS / watchOS ── direct provider HTTPS ── shared model ── widgets / complications
```

## Provider quota path

`mac/rinq/collectors.py` selects providers with an API key or supported local
account. Up to eight providers are fetched concurrently. A failed provider
retains an unavailable status row without failing other providers. Logs contain
the endpoint without query parameters or credentials and the exception class.
An explicit `collectors: ["mock"]` keeps the collector in offline demo mode.

On macOS, `GET /config` exposes `supportsQuota` separately from
`hasCredential`, `hasKeySet` and `tracking`. Credentials enable collection
unless `trackingOff` contains the provider. The Providers tab separates
unsupported rows and never requests new credentials for them. Local IDE
detection in `integrations` is independent of provider quotas.

The macOS daemon reads the OpenRouter key budget via `GET /api/v1/key`.
It uses the current key limit and remaining limit, not account credits or
lifetime usage. iOS/watchOS do not implement this adapter.

`usedValue`, `totalValue`, and `valueUnit` are the quota contract.
`usedPercent` is only the normalized rendering value. Each macOS quota row has
its own trailing ring; iOS/watchOS retain their shared native ring views.

## Local agent path

`mac/rinq/usage.py` indexes structured token counts and source metadata in
SQLite. The index keeps 31 days of counters. `/usage` reports totals from the
start of the local calendar month through today alongside the configured
rolling window. It supports Codex, TraeX, Claude Code, ZCode, OMP, and Pi. Conversation
content is excluded from that index. Rinq does not scan or display agent
sessions.

## UI and distribution

The macOS popover is at most 480 points wide and uses up to 62% of the visible
screen height, including its outer frame. Sparse dashboards retain a minimum
content height of 316 points when the screen permits.
Hover shows the latest snapshot without starting requests or explicitly activating
the app. Clicking the menu item pins the preview and refreshes it. Scheduled and
manual reads share in-flight requests per endpoint. Quota alerts and menu bar
updates do not wait for local usage indexing or configuration reads.
Alerts follow the current alert state: dismissing restores the compact layout and
removes the alert slot. Rapid usage is measured over 5, 15, and 30 minute
windows with per-window locks; a shorter window carries the higher urgency.

Source installs use `install.sh`. DMG bundles use `DaemonSetup.swift` and the
bundled `install-daemon.sh` for bootstrap. `scripts/build-dmg.sh` and
`scripts/release.sh` provide the v0.1.8 distribution path. Building the menu-bar
executable does not install or restart the user's runtime.

The daemon binds to `127.0.0.1:7788` by default. Configuration and account
connection writes are restricted to loopback clients. The iOS/watchOS clients
fetch providers directly and do not use the Mac daemon.
JSON responses use `Cache-Control: no-store` and do not grant cross-origin
browser access, so arbitrary websites cannot read local quota and usage data.
