import SwiftUI

struct DashboardView: View {
    @ObservedObject var store: Store
    let layout: PopoverLayout

    var body: some View {
        Group {
            if layout.scrolls {
                ScrollView { content }
            } else {
                // Center the dashboard vertically inside the popover's
                // minimum height so a sparse window (a single source, or the
                // empty state) reads as a quiet dashboard, not a stub.
                VStack(spacing: 0) {
                    Spacer(minLength: 0)
                    content
                    Spacer(minLength: 0)
                }
            }
        }
    }

    private var content: some View {
        let allRings = store.status?.rings ?? []
        return VStack(spacing: 0) {
            if allRings.isEmpty {
                Text("No active rings. Add a provider in the Providers tab.")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: .infinity)
                    .frame(height: PopoverLayout.emptyRowsHeight)
                    .padding(.horizontal, 14)
            } else {
                VStack(spacing: 0) {
                    ForEach(allRings) { ring in
                        ProviderQuotaRow(
                            ring: ring,
                            alerts: store.alerts
                        )
                    }
                }
                .padding(.horizontal, 12)
                .padding(.top, 8)
            }

            Spacer(minLength: 0)

            Text(updated)
                .font(.system(size: 10))
                .foregroundStyle(.secondary)
                .padding(.top, 4)
                .padding(.bottom, 6)
        }
        .frame(maxWidth: .infinity)
    }

    private var updated: String {
        guard let t = store.status?.updatedAt else { return "waiting for rinq daemon…" }
        let f = DateFormatter()
        f.dateFormat = "HH:mm"
        return "updated \(f.string(from: Date(timeIntervalSince1970: TimeInterval(t))))"
    }
}

struct SettingsView: View {
    @ObservedObject var store: Store

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                if let vendors = store.settings?.vendors {
                    let available = vendors.filter(\.canReadQuota)
                    let unsupported = vendors.filter { !$0.canReadQuota }
                    providerGroup("Quota providers", vendors: available)
                    if !unsupported.isEmpty {
                        providerGroup("Live quota unavailable", vendors: unsupported)
                    }
                } else {
                    Text("Connecting to rinq daemon…")
                        .foregroundStyle(.secondary)
                        .padding(8)
                }

                GroupBox("Ring order") {
                    if let rings = store.status?.rings, !rings.isEmpty {
                        RingOrderView(store: store, rings: rings)
                            .padding(.vertical, 4)
                    } else {
                        Text("No active rings — add a provider key.")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .padding(8)
                    }
                }
            }
            .padding(12)
        }
        .frame(maxWidth: .infinity)
    }

    /// Keep unsupported accounts discoverable without asking for credentials.
    private func providerGroup(_ title: String, vendors: [VendorInfo]) -> some View {
        GroupBox(title) {
            VStack(spacing: 0) {
                ForEach(vendors) { vendor in
                    ProviderRow(store: store, vendor: vendor)
                        .padding(.vertical, 5)
                    if vendor.id != vendors.last?.id { Divider() }
                }
            }
        }
    }
}

struct ProviderRow: View {
    @ObservedObject var store: Store
    let vendor: VendorInfo
    @State private var expanded = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            header
            if expanded { details }
        }
    }

    /// The whole bar toggles the details, so expanding does not depend on
    /// hitting the disclosure triangle.
    private var header: some View {
        HStack(spacing: 8) {
            Button { expanded.toggle() } label: {
                HStack(spacing: 6) {
                    Circle().fill(Palette.color(vendor.accent)).frame(width: 10, height: 10)
                    Text(vendor.label).font(.system(size: 12, weight: .medium))
                    Image(systemName: expanded ? "chevron.down" : "chevron.right")
                        .font(.system(size: 9, weight: .semibold))
                        .foregroundStyle(.tertiary)
                    Spacer(minLength: 6)
                    Text(capability)
                        .font(.system(size: 10))
                        .foregroundStyle(.secondary)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(vendor.label + ", " + capability)

            if vendor.canReadQuota || vendor.hasCredential {
                Toggle("", isOn: tracking)
                    .labelsHidden()
                    .accessibilityLabel("Track " + vendor.label)
                    .toggleStyle(.switch)
                    .tint(.green)
                    .controlSize(.small)
                    .disabled(!vendor.hasCredential || store.isSaving(vendor.id))
                    .help(trackingHelp)
            }
        }
    }

    private var details: some View {
        VStack(alignment: .leading, spacing: 8) {
            if vendor.canReadQuota && vendor.id != "codex" {
                HStack {
                    SecureField(vendor.id == "openai" ? "Admin API key" : "API key", text: Binding(
                        get: { store.keyDraft(vendor.id) },
                        set: { store.setDraft(vendor.id, $0) }))
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11))
                    Button {
                        Task { await store.saveKey(vendor.id) }
                    } label: {
                        HStack(spacing: 4) {
                            if store.isSaving(vendor.id) {
                                ProgressView()
                                    .controlSize(.small)
                                Text("Saving…")
                            } else {
                                Text("Save")
                            }
                        }
                    }
                    .controlSize(.small)
                    .disabled(store.isSaving(vendor.id) || store.keyDraft(vendor.id).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
            if let error = store.saveError(vendor.id) {
                Text(error)
                    .font(.system(size: 10))
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if vendor.hasKeySet {
                HStack {
                    Button("Clear key", role: .destructive) { Task { await store.clearKey(vendor.id) } }
                        .controlSize(.small)
                        .disabled(store.isSaving(vendor.id))
                    Spacer()
                }
            }
            Text(hint)
                .font(.system(size: 10)).foregroundStyle(.secondary)
        }
        .padding(.vertical, 4)
    }

    private var tracking: Binding<Bool> {
        Binding(
            get: { vendor.tracking },
            set: { on in Task { await store.setTracking(vendor.id, on) } }
        )
    }

    private var capability: String {
        guard vendor.canReadQuota else { return "No quota adapter" }
        switch vendor.id {
        case "codex": return "Local login"
        case "zhipu": return "Plan / balance"
        case "openrouter": return "Key budget"
        case "openai": return "Org spend"
        case "jina": return "Token pool"
        default: return vendor.kind == "subscription" ? "Plan limits" : "Balance"
        }
    }

    private var trackingHelp: String {
        if !vendor.canReadQuota { return "Show or hide the unsupported status row" }
        if !vendor.hasCredential && vendor.id == "codex" { return "Sign in to Codex locally" }
        if !vendor.hasCredential { return "Add a credential below to track this provider" }
        return vendor.tracking ? "Quota tracking is on" : "Quota tracking is cancelled"
    }

    private var hint: String {
        if !vendor.canReadQuota { return "Rinq has no live quota integration for this provider. No key is needed." }
        if vendor.id == "openrouter" {
            return "Use an ordinary OpenRouter key with a spending limit. Shows its USD budget only, not your account balance. No management key needed."
        }
        if vendor.id == "openai" { return "Use an organization admin key to read API costs. This does not track ChatGPT subscriptions." }
        if vendor.trackingCancelled {
            return "Quota tracking is cancelled. Rinq keeps the credential but stops fetching this vendor and hides its rings."
        }
        if vendor.id == "codex" {
            return "Reads the Codex ChatGPT login automatically (no key needed)."
        }
        return "Paste the API key from this provider's console. Stored locally in ~/.rinq/config.json, sent only to this vendor."
    }
}
