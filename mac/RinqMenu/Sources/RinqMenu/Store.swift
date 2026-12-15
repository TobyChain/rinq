import Foundation

@MainActor
final class Store: ObservableObject {
    @Published var status: Status?
    @Published var settings: SettingsInfo?
    @Published var usage: UsageSummary?
    @Published var alerts: [QuotaAlert] = []
    @Published var drafts: [String: String] = [:]
    @Published private var savingProviders: Set<String> = []
    @Published private var saveErrors: [String: String] = [:]

    let port: Int
    private var alertMonitor: QuotaAlertMonitor
    private var base: String { "http://127.0.0.1:\(port)" }

    init(
        port: Int = Int(ProcessInfo.processInfo.environment["RINQ_PORT"] ?? "7788") ?? 7788,
        alertDefaults: UserDefaults = .standard
    ) {
        self.port = port
        alertMonitor = QuotaAlertMonitor(defaults: alertDefaults)
    }

    private var settingsTask: Task<Void, Never>?
    private var usageTask: Task<Void, Never>?
    private var statusTask: Task<Bool, Never>?

    /// Keep one read per endpoint in flight. Local indexing must not delay alerts.
    @discardableResult
    func refresh() async -> Bool {
        if settingsTask == nil {
            settingsTask = Task {
                let result: SettingsInfo? = await fetch("/config")
                guard !Task.isCancelled else { return }
                settings = result
                settingsTask = nil
            }
        }
        if usageTask == nil {
            usageTask = Task {
                usage = await fetch("/usage")
                usageTask = nil
            }
        }
        return await reloadStatus()
    }

    /// Share the quota sample and evaluate its alert windows exactly once.
    private func reloadStatus() async -> Bool {
        if let statusTask { return await statusTask.value }
        let task = Task {
            let fetchedStatus: Status? = await fetch("/status")
            guard !Task.isCancelled else { return false }
            statusTask = nil
            status = fetchedStatus
            guard let fetchedStatus else { return false }
            let evaluation = alertMonitor.evaluate(rings: fetchedStatus.rings)
            alerts = evaluation.active
            return evaluation.shouldPresent
        }
        statusTask = task
        return await task.value
    }

    func keyDraft(_ id: String) -> String { drafts[id] ?? "" }

    func setDraft(_ id: String, _ v: String) {
        drafts[id] = v
        saveErrors[id] = nil
    }

    func isSaving(_ id: String) -> Bool { savingProviders.contains(id) }

    func saveError(_ id: String) -> String? { saveErrors[id] }

    /// Commit one key per provider and leave any later edits intact.
    func saveKey(_ id: String) async {
        let draft = keyDraft(id)
        let key = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !key.isEmpty, savingProviders.insert(id).inserted else { return }
        defer { savingProviders.remove(id) }
        saveErrors[id] = nil
        let result = await patch(["keys": [id: key]])
        guard keyDraft(id) == draft else { return }
        if result != nil {
            drafts[id] = ""
        } else {
            saveErrors[id] = "Save failed. Check the Rinq daemon and try again."
        }
    }

    func clearKey(_ id: String) async {
        await patch(["keys": [id: ""]])
    }

    /// Cancel or resume quota tracking for one vendor. The credential is kept.
    func setTracking(_ id: String, _ on: Bool) async {
        await patch(["tracking": [id: on]])
    }

    func saveRingOrder(_ ids: [String]) async {
        await patch(["ringOrder": ids])
    }

    @discardableResult
    func dismissAlerts() -> Bool {
        guard !alerts.isEmpty else { return false }
        alertMonitor.dismiss(alerts: alerts)
        alerts = []
        return true
    }

    @discardableResult
    private func patch(_ body: [String: Any]) async -> SettingsInfo? {
        guard let url = URL(string: "\(base)/config"),
              let data = try? JSONSerialization.data(withJSONObject: body) else { return nil }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = data
        do {
            let (respData, response) = try await URLSession.shared.data(for: req)
            guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else { return nil }
            if let wrapped = try? JSONDecoder().decode(ConfigResponse.self, from: respData) {
                // Reads started before the write may still contain the old configuration.
                settingsTask?.cancel()
                settingsTask = nil
                statusTask?.cancel()
                statusTask = nil
                settings = wrapped.config
                _ = await reloadStatus()
                return wrapped.config
            }
        } catch {}
        return nil
    }

    private func fetch<T: Decodable>(_ path: String, timeout: TimeInterval = 60) async -> T? {
        guard let url = URL(string: "\(base)\(path)") else { return nil }
        var request = URLRequest(url: url)
        request.timeoutInterval = timeout
        do {
            let (data, resp) = try await URLSession.shared.data(for: request)
            guard let http = resp as? HTTPURLResponse, http.statusCode == 200 else { return nil }
            return try? JSONDecoder().decode(T.self, from: data)
        } catch { return nil }
    }

    private struct ConfigResponse: Decodable { let config: SettingsInfo }
}
