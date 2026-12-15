import SwiftUI

struct RingArc: View {
    let ring: Ring
    var alert: QuotaAlert?
    let lineWidth: CGFloat
    @State private var pulse = false

    private var pct: Int {
        ring.fillPercent
    }

    var body: some View {
        ZStack {
            Circle().stroke(alertTrackColor.opacity(0.22), lineWidth: lineWidth)
            Circle()
                .trim(from: 0, to: CGFloat(pct) / 100)
                .stroke(alertColor,
                        style: StrokeStyle(lineWidth: lineWidth, lineCap: .round))
                .rotationEffect(.degrees(-90))
                .opacity(isPulsing ? 0.55 : 1)
        }
        .contentShape(Circle())
        .help(ring.hoverText)
        .onAppear { updatePulse(active: alert != nil) }
        .onChange(of: alert != nil) { active in updatePulse(active: active) }
    }

    private var alertColor: Color {
        if !ring.hasQuotaValue { return .secondary }
        switch alert?.level {
        case .extreme: return .pink
        case .critical: return .red
        case .warning: return .orange
        case nil: return Palette.color(ring.accent)
        }
    }

    private var alertTrackColor: Color {
        alert == nil ? Palette.color(ring.accent) : alertColor
    }

    private var isPulsing: Bool { alert != nil && pulse }

    private func updatePulse(active: Bool) {
        if active {
            pulse = false
            withAnimation(.easeInOut(duration: 0.8).repeatForever(autoreverses: true)) {
                pulse = true
            }
        } else {
            withAnimation(nil) { pulse = false }
        }
    }
}

/// One provider per row: identity and quota text on the leading side, a
/// standalone progress ring with the percentage at the trailing edge.
struct ProviderQuotaRow: View {
    let ring: Ring
    var alerts: [QuotaAlert] = []
    @State private var pulse = false

    var body: some View {
        HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 3) {
                if let alert {
                    Text(ring.label)
                        .font(.system(size: 13, weight: .semibold))
                        .lineLimit(1)
                    Text(alert.message)
                        .font(.system(size: 10))
                        .foregroundStyle(alertColor)
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                } else {
                    HStack(spacing: 4) {
                        Text(ring.label)
                            .font(.system(size: 13, weight: .semibold))
                            .lineLimit(1)
                        Spacer(minLength: 4)
                        if let remainingText {
                            Text(remainingText)
                                .font(.system(size: 10, weight: .semibold, design: .rounded))
                                .foregroundStyle(.primary)
                                .lineLimit(1)
                                .minimumScaleFactor(0.72)
                        }
                    }
                    HStack(spacing: 4) {
                        Text(valueText)
                            .font(.system(size: 10))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .minimumScaleFactor(0.72)
                        Spacer(minLength: 2)
                        if let resetText = ring.resetText {
                            Text(resetText)
                                .font(.system(size: 10, weight: .medium))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                                .minimumScaleFactor(0.72)
                        }
                    }
                }
            }
            Spacer(minLength: 6)
            ZStack {
                RingArc(ring: ring, alert: alert, lineWidth: 4.5)
                Text(ring.ringCenterText)
                    .font(.system(size: 9, weight: .bold, design: .rounded))
                    .foregroundStyle(alert == nil ? .primary : alertColor)
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)
            }
            .frame(width: 36, height: 36)
        }
        .padding(.horizontal, 10)
        .frame(height: PopoverLayout.providerRowHeight - 2)
        .padding(.vertical, 1)
        .background(alertColor.opacity(isPulsing ? 0.14 : 0.05), in: RoundedRectangle(cornerRadius: 8))
        .help(ring.hoverText)
        .onAppear { updatePulse(active: alert != nil) }
        .onChange(of: alert != nil) { active in updatePulse(active: active) }
    }

    private var alert: QuotaAlert? { alerts.first { $0.ringID == ring.id } }
    private var isPulsing: Bool { alert != nil && pulse }

    private var alertColor: Color {
        if !ring.hasQuotaValue { return .secondary }
        switch alert?.level {
        case .extreme: return .pink
        case .critical: return .red
        case .warning: return .orange
        case nil: return Palette.color(ring.accent)
        }
    }

    private var valueText: String {
        if !ring.hasQuotaValue {
            if let detail = ring.statusDetail, !detail.isEmpty { return detail }
            if ring.remaining != nil { return "No reference amount set" }
        }
        return ring.valueText
    }

    private var remainingText: String? {
        if let remaining = ring.remaining {
            let unit = ring.valueUnit == nil ? (ring.currency ?? "") : ""
            let value = [ring.formatValue(remaining), unit].filter { !$0.isEmpty }.joined(separator: " ")
            return "\(value) remaining"
        }
        guard let usedPercent = ring.usedPercent else { return nil }
        let percent = max(0, ring.remainingPercent ?? (100 - usedPercent))
        return "\(percent)% remaining"
    }

    private func updatePulse(active: Bool) {
        if active {
            pulse = false
            withAnimation(.easeInOut(duration: 0.8).repeatForever(autoreverses: true)) {
                pulse = true
            }
        } else {
            withAnimation(nil) { pulse = false }
        }
    }
}

struct AlertBanner: View {
    let alerts: [QuotaAlert]
    @State private var pulse = false

    private var highestLevel: QuotaAlertLevel {
        alerts.map(\.level).max { $0.priority < $1.priority } ?? .warning
    }

    private var title: String {
        if alerts.contains(where: { $0.reason == .exhausted }) { return "Quota exhausted" }
        switch highestLevel {
        case .extreme: return "Extreme usage spike"
        case .critical: return "Quota critical"
        case .warning: return "Quota alert"
        }
    }

    private var icon: String {
        if alerts.contains(where: { $0.reason == .exhausted }) {
            return "exclamationmark.octagon.fill"
        }
        switch highestLevel {
        case .extreme: return "bolt.fill"
        case .critical: return "exclamationmark.octagon.fill"
        case .warning: return "flame.fill"
        }
    }

    private var tint: Color {
        if alerts.contains(where: { $0.reason == .exhausted }) { return .red }
        switch highestLevel {
        case .extreme: return .pink
        case .critical: return .red
        case .warning: return .orange
        }
    }

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: icon)
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.system(size: 11, weight: .bold))
                Text(alerts.prefix(2).map(\.message).joined(separator: " · "))
                    .font(.system(size: 10))
                    .lineLimit(1)
            }
            Spacer(minLength: 0)
            Text("Click anywhere")
                .font(.system(size: 9, weight: .medium))
                .foregroundStyle(.secondary)
        }
        .foregroundStyle(tint)
        .padding(.horizontal, 10)
        .padding(.vertical, 7)
        .background(tint.opacity(pulse ? 0.18 : 0.08), in: RoundedRectangle(cornerRadius: 9))
        .animation(.easeInOut(duration: 0.8).repeatForever(autoreverses: true), value: pulse)
        .onAppear { pulse = true }
    }
}
