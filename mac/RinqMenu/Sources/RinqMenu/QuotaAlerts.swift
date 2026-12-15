import Foundation

enum QuotaAlertLevel: String, Codable, Hashable {
    case warning
    case critical
    case extreme

    var priority: Int {
        switch self {
        case .warning: return 1
        case .critical: return 2
        case .extreme: return 3
        }
    }
}

enum QuotaAlertReason: String, Codable, Hashable {
    case rapidUsage
    case lowQuota
    case exhausted
}

struct QuotaAlert: Codable, Identifiable, Hashable {
    let ringID: String
    let label: String
    let level: QuotaAlertLevel
    let reason: QuotaAlertReason
    let message: String
    /// Present for rapid-usage alerts so each measurement window owns a
    /// separate alert identity and lock.
    let windowMins: Int?

    init(
        ringID: String,
        label: String,
        level: QuotaAlertLevel,
        reason: QuotaAlertReason,
        message: String,
        windowMins: Int? = nil
    ) {
        self.ringID = ringID
        self.label = label
        self.level = level
        self.reason = reason
        self.message = message
        self.windowMins = windowMins
    }

    var id: String {
        if reason == .rapidUsage, let windowMins {
            return "\(ringID):\(reason.rawValue):\(windowMins)"
        }
        return "\(ringID):\(reason.rawValue)"
    }

    /// One alert per ring is shown. Exhaustion wins, then the 5-minute window,
    /// the 15-minute window, low quota, and finally the 30-minute window.
    var urgencyRank: Int {
        switch reason {
        case .exhausted: return 5
        case .lowQuota: return 2
        case .rapidUsage:
            switch windowMins ?? 30 {
            case ...5: return 4
            case ...15: return 3
            default: return 1
            }
        }
    }
}

struct QuotaAlertEvaluation {
    let active: [QuotaAlert]
    let shouldPresent: Bool
}

private struct UsageSample: Codable {
    let usedPercent: Int
    let at: Date
}

/// Sliding windows used for rapid-usage detection. A shorter window is a
/// sharper signal and carries a higher urgency level.
private enum RapidWindow: Int, CaseIterable {
    case five = 5
    case fifteen = 15
    case thirty = 30

    var duration: TimeInterval { TimeInterval(rawValue * 60) }
    /// Accept a baseline a little older than the exact window edge so normal
    /// thirty-second sampling still matches, without letting a much older
    /// sample masquerade as a shorter window.
    var maximumAge: TimeInterval { duration * 1.25 }

    var increaseThreshold: Int {
        switch self {
        case .five: return 6
        case .fifteen: return 12
        case .thirty: return 20
        }
    }

    var level: QuotaAlertLevel {
        switch self {
        case .five: return .extreme
        case .fifteen: return .critical
        case .thirty: return .warning
        }
    }
}

struct QuotaAlertMonitor {
    private static let stateKey = "rinq.quota-alert-state.v2"
    private static let maximumSampleAge: TimeInterval = 45 * 60
    /// Keep a dismissed alert hidden across a short detection flicker.
    private static let dismissalGrace: TimeInterval = 15 * 60
    private static let defaultLockDuration: TimeInterval = 60 * 60

    private struct State: Codable {
        var samples: [String: [UsageSample]] = [:]
        var lastVisibleIDs: Set<String> = []
        var dismissedIDs: Set<String> = []
        var lastDetectedAt: [String: Date] = [:]
        var lockedUntil: [String: Date] = [:]
    }

    private let defaults: UserDefaults
    private var state: State

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        if let data = defaults.data(forKey: Self.stateKey),
           let stored = try? JSONDecoder().decode(State.self, from: data) {
            state = stored
        } else {
            state = State()
        }
    }

    mutating func evaluate(rings: [Ring], now: Date = Date()) -> QuotaAlertEvaluation {
        var detected: [QuotaAlert] = []
        var currentSamples: [String: [UsageSample]] = [:]

        for ring in rings {
            guard let used = ring.usedPercent else { continue }
            let history = (state.samples[ring.id] ?? [])
                .filter { now.timeIntervalSince($0.at) <= Self.maximumSampleAge }
            currentSamples[ring.id] = history + [UsageSample(usedPercent: used, at: now)]
            if let alert = alert(for: ring, usedPercent: used, now: now) {
                detected.append(alert)
            }
        }

        let detectedIDs = Set(detected.map(\.id))
        for id in detectedIDs {
            state.lastDetectedAt[id] = now
        }
        state.dismissedIDs = state.dismissedIDs.filter { id in
            detectedIDs.contains(id)
                || now.timeIntervalSince(state.lastDetectedAt[id] ?? .distantPast) < Self.dismissalGrace
        }
        state.lockedUntil = state.lockedUntil.filter { $0.value > now }
        let retainedIDs = detectedIDs
            .union(state.dismissedIDs)
            .union(Set(state.lockedUntil.keys))
        state.lastDetectedAt = state.lastDetectedAt.filter { retainedIDs.contains($0.key) }

        let visible = detected
            .filter { !state.dismissedIDs.contains($0.id) }
            .sorted { lhs, rhs in
                if lhs.level.priority != rhs.level.priority {
                    return lhs.level.priority > rhs.level.priority
                }
                return lhs.id < rhs.id
            }
        let visibleIDs = Set(visible.map(\.id))
        var shouldPresent = false
        for alert in visible where !state.lastVisibleIDs.contains(alert.id) {
            if let lockedUntil = state.lockedUntil[alert.id], lockedUntil > now {
                continue
            }
            shouldPresent = true
            lock(alert, now: now)
        }

        state.samples = currentSamples
        state.lastVisibleIDs = visibleIDs
        persist()
        return QuotaAlertEvaluation(active: visible, shouldPresent: shouldPresent)
    }

    mutating func dismiss(alerts: [QuotaAlert], now: Date = Date()) {
        let ids = Set(alerts.map(\.id))
        guard !ids.isEmpty else { return }
        state.dismissedIDs.formUnion(ids)
        for alert in alerts {
            state.lastDetectedAt[alert.id] = now
            lock(alert, now: now)
        }
        state.lastVisibleIDs.subtract(ids)
        persist()
    }

    private func alert(for ring: Ring, usedPercent: Int, now: Date) -> QuotaAlert? {
        var candidates: [QuotaAlert] = []
        let remaining = ring.remainingPercent ?? (100 - usedPercent)

        if usedPercent >= 100 || remaining <= 0 {
            candidates.append(QuotaAlert(
                ringID: ring.id,
                label: ring.label,
                level: .critical,
                reason: .exhausted,
                message: "\(ring.label) quota exhausted"
            ))
        } else if let threshold = lowQuotaThreshold(for: ring), remaining < threshold {
            candidates.append(QuotaAlert(
                ringID: ring.id,
                label: ring.label,
                level: .warning,
                reason: .lowQuota,
                message: "\(ring.label) has \(remaining)% remaining"
            ))
        }

        if let rapid = rapidAlert(for: ring, usedPercent: usedPercent, now: now) {
            candidates.append(rapid)
        }

        return candidates.max { lhs, rhs in
            if lhs.urgencyRank != rhs.urgencyRank {
                return lhs.urgencyRank < rhs.urgencyRank
            }
            return lhs.id > rhs.id
        }
    }

    private func rapidAlert(for ring: Ring, usedPercent: Int, now: Date) -> QuotaAlert? {
        let history = state.samples[ring.id] ?? []
        for window in RapidWindow.allCases {
            guard let baseline = history
                .filter({
                    let age = now.timeIntervalSince($0.at)
                    return age >= window.duration && age <= window.maximumAge
                })
                .max(by: { $0.at < $1.at })
            else { continue }
            let increase = usedPercent - baseline.usedPercent
            guard increase > window.increaseThreshold else { continue }
            return QuotaAlert(
                ringID: ring.id,
                label: ring.label,
                level: window.level,
                reason: .rapidUsage,
                message: "\(ring.label) used +\(increase)% in \(window.rawValue) min",
                windowMins: window.rawValue
            )
        }
        return nil
    }

    private func lowQuotaThreshold(for ring: Ring) -> Int? {
        guard ring.kind == "window", let windowMins = ring.windowMins else { return nil }
        if windowMins <= 300 { return 30 }
        if windowMins >= 10080 { return 10 }
        return nil
    }

    /// Lock the triggering window and every longer window for the same ring.
    /// A 5-minute spike therefore cannot cascade into a 15- or 30-minute
    /// reminder after the short alert is dismissed.
    private mutating func lock(_ alert: QuotaAlert, now: Date) {
        guard alert.reason == .rapidUsage, let windowMins = alert.windowMins else {
            setLock(alert.id, until: now.addingTimeInterval(Self.defaultLockDuration))
            return
        }
        for window in RapidWindow.allCases where window.rawValue >= windowMins {
            let id = "\(alert.ringID):\(QuotaAlertReason.rapidUsage.rawValue):\(window.rawValue)"
            setLock(id, until: now.addingTimeInterval(window.duration))
        }
    }

    private mutating func setLock(_ id: String, until: Date) {
        if let existing = state.lockedUntil[id], existing > until { return }
        state.lockedUntil[id] = until
    }

    private func persist() {
        guard let data = try? JSONEncoder().encode(state) else { return }
        defaults.set(data, forKey: Self.stateKey)
    }
}
