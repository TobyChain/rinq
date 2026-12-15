## Problem

Rapid-usage alerts used one 25–45 minute lookback with a fixed 20-point
increase. A sustained spike could re-arm after the old sample aged out, and a
brief detection flicker dropped the dismissal, so the same condition kept
reopening the popover. Dismissing also left the alert slot reserved until the
popover closed, which made the interface look stuck in an alert layout.

## Decision

Measure rapid usage over three sliding windows: 5 minutes (more than 6 points,
`extreme`), 15 minutes (more than 12 points, `critical`), and 30 minutes (more
than 20 points, `warning`). A baseline sample must be within the window plus a
25% tolerance, so a much older sample cannot masquerade as a shorter window.
Each ring reports the highest-ranked candidate: exhausted, 5-minute, 15-minute,
low quota, then 30-minute.

Give every alert identity a per-window lock. Presenting an alert locks it for
the window duration (5/15/30 minutes); low-quota and exhausted alerts lock for
60 minutes. Dismissal uses the same lock and hides the alert while the
condition persists. A dismissed alert survives up to 15 minutes of continuous
non-detection before it can re-arm. Clicks inside the popover are acknowledged
through the existing local AppKit event monitor, and the root layout follows
the current alert state so dismissal restores the compact height.

## Alternatives considered

- Keep the single 30-minute rule and only add a cooldown: rejected because it
  cannot distinguish a sharp 5-minute spike from a slow 30-minute climb.
- Present all three windows at once: rejected because one ring would emit up to
  three simultaneous messages and make the banner noisy.
- Persist dismissal forever until quota reset: rejected because a transient
  provider glitch could hide a real recurrence for hours.
- Keep the alert slot until the popover closes: rejected because the user
  reported the leftover slot as the display not returning to normal.

## Consequences

- A 5-minute spike is surfaced as `extreme`, a 15-minute spike as `critical`,
  and a 30-minute spike as `warning`.
- The same window cannot reopen the popover repeatedly within its lock period.
- Dismissing an alert restores the compact popover layout immediately.
- The persisted state key is `rinq.quota-alert-state.v2`; the v1 sample and
  dismissal state is intentionally discarded once on upgrade.
- Thresholds and the 15-minute dismissal grace must stay in sync with
  `QuotaAlertTests` and `AGENTS.md`.
