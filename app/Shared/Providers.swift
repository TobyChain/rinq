import Foundation

/// Fetches per-vendor quota rings directly from each provider. No Mac relay.
/// Each call tolerates missing keys and unexpected shapes, returning either
/// the parsed rings or an empty array so the aggregator can skip it.
enum TRProviders {

    static func fetchAll(using settings: TRSettings) async -> TRStatus {
        let enabled = settings.enabledVendors
        var rings: [TRRing] = []

        await withTaskGroup(of: [TRRing].self) { group in
            for vendor in TRVendor.allCases where enabled.contains(vendor) {
                group.addTask { await ringsFor(vendor, settings: settings) }
            }
            for await vendorRings in group {
                rings.append(contentsOf: vendorRings)
            }
        }

        let status = TRStatus(version: 1, updatedAt: Int(Date().timeIntervalSince1970), rings: rings)
        TRStatusCache.shared.store(status)
        return status
    }

    static func ringsFor(_ vendor: TRVendor, settings: TRSettings) async -> [TRRing] {
        let key = settings.key(vendor)
        switch vendor {
        case .chatgpt:
            return await fetchChatGPT(token: key, account: settings.chatGPTAccountId)
        case .minimax:
            return key.isEmpty ? [] : await fetchMiniMax(key: key)
        case .deepseek:
            return key.isEmpty ? [] : await fetchDeepSeek(key: key)
        case .moonshot:
            return key.isEmpty ? [] : await fetchMoonshot(key: key)
        case .zhipu:
            return key.isEmpty ? [] : await fetchZhipu(key: key)
        case .openai:
            return key.isEmpty ? [] : await fetchOpenAISpend(key: key)
        case .jina:
            return key.isEmpty ? [] : await fetchJina(key: key)
        }
    }

    // MARK: - HTTP

    private static func getJSON(_ url: String, headers: [String: String]) async -> [String: Any]? {
        guard let u = URL(string: url) else { return nil }
        var req = URLRequest(url: u)
        req.timeoutInterval = 20
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        for (k, v) in headers { req.setValue(v, forHTTPHeaderField: k) }
        do {
            let (data, resp) = try await URLSession.shared.data(for: req)
            guard let http = resp as? HTTPURLResponse, (200...299).contains(http.statusCode) else { return nil }
            return try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        } catch {
            return nil
        }
    }

    private static func int(_ any: Any?) -> Int? {
        if let i = any as? Int { return i }
        if let d = any as? Double { return Int(d) }
        if let s = any as? String, let d = Double(s) { return Int(d) }
        return nil
    }

    private static func double(_ any: Any?) -> Double? {
        if let d = any as? Double { return d }
        if let i = any as? Int { return Double(i) }
        if let s = any as? String { return Double(s) }
        return nil
    }

    // MARK: - ChatGPT / Codex (unofficial subscription usage)

    private static func fetchChatGPT(token: String, account: String) async -> [TRRing] {
        guard !token.isEmpty else { return [] }
        var headers = ["Authorization": "Bearer \(token)"]
        if !account.isEmpty { headers["ChatGPT-Account-Id"] = account }
        guard let json = await getJSON("https://chatgpt.com/backend-api/wham/usage", headers: headers),
              let rl = json["rate_limit"] as? [String: Any] else { return [] }

        var rings: [TRRing] = []
        var seen = Set<String>()
        if let primary = rl["primary_window"] as? [String: Any] {
            let ring = codexRing(
                primary, fallbackID: "codex-5h",
                fallbackLabel: "Codex 5h", fallbackAccent: "blue"
            )
            if seen.insert(ring.id).inserted { rings.append(ring) }
        }
        if let secondary = rl["secondary_window"] as? [String: Any] {
            let ring = codexRing(
                secondary, fallbackID: "codex-week",
                fallbackLabel: "Codex week", fallbackAccent: "indigo"
            )
            if seen.insert(ring.id).inserted { rings.append(ring) }
        }
        return rings
    }

    /// Codex Pro plans expose only a weekly window in `primary_window`; the
    /// response slot does not decide whether a window is 5-hour or weekly.
    private static func codexRing(
        _ window: [String: Any],
        fallbackID: String,
        fallbackLabel: String,
        fallbackAccent: String
    ) -> TRRing {
        let seconds = int(window["limit_window_seconds"]) ?? 0
        let id: String
        let label: String
        let accent: String
        if seconds >= 6 * 24 * 3600 {
            id = "codex-week"; label = "Codex week"; accent = "indigo"
        } else if seconds > 0 && seconds <= 6 * 3600 {
            id = "codex-5h"; label = "Codex 5h"; accent = "blue"
        } else {
            id = fallbackID; label = fallbackLabel; accent = fallbackAccent
        }
        let mins = seconds > 0 ? seconds / 60 : (id == "codex-5h" ? 300 : 10080)
        return TRRing(
            id: id, label: label, vendor: "codex", kind: "window",
            usedPercent: int(window["used_percent"]).map(clamp),
            remainingPercent: nil, remaining: nil, currency: nil,
            resetsAt: int(window["reset_at"]),
            windowMins: mins,
            accent: accent, spentUsd: nil, budgetUsd: nil,
            usedValue: int(window["used_percent"]).map(Double.init), totalValue: 100,
            valueUnit: "percent", status: nil)
    }

    // MARK: - MiniMax coding plan

    private static func fetchMiniMax(key: String) async -> [TRRing] {
        guard let json = await getJSON("https://api.minimaxi.com/v1/api/openplatform/coding_plan/remains",
                                      headers: ["Authorization": "Bearer \(key)"]) else { return [] }
        let remains = (json["model_remains"] as? [[String: Any]]) ?? []
        guard let general = remains.first(where: { ($0["model_name"] as? String) == "general" }) else { return [] }
        let intervalRemaining = int(general["current_interval_remaining_percent"]) ?? 100
        let weeklyRemaining = int(general["current_weekly_remaining_percent"]) ?? 100
        let intervalUsed = int(general["current_interval_usage_count"]) ?? 0
        let intervalTotal = int(general["current_interval_total_count"]) ?? 0
        let weeklyUsed = int(general["current_weekly_usage_count"]) ?? 0
        let weeklyTotal = int(general["current_weekly_total_count"]) ?? 0
        return [
            TRRing(id: "minimax-5h", label: "MiniMax 5h", vendor: "minimax", kind: "window",
                   usedPercent: 100 - clamp(intervalRemaining), remainingPercent: nil, remaining: nil, currency: nil,
                   resetsAt: (int(general["end_time"])).map { $0 / 1000 }, windowMins: 300,
                   accent: "orange", spentUsd: nil, budgetUsd: nil,
                   usedValue: Double(intervalTotal > 0 ? intervalUsed : 100 - intervalRemaining),
                   totalValue: Double(intervalTotal > 0 ? intervalTotal : 100),
                   valueUnit: intervalTotal > 0 ? "requests" : "percent", status: nil),
            TRRing(id: "minimax-week", label: "MiniMax week", vendor: "minimax", kind: "window",
                   usedPercent: 100 - clamp(weeklyRemaining), remainingPercent: nil, remaining: nil, currency: nil,
                   resetsAt: (int(general["weekly_end_time"])).map { $0 / 1000 }, windowMins: 10080,
                   accent: "red", spentUsd: nil, budgetUsd: nil,
                   usedValue: Double(weeklyTotal > 0 ? weeklyUsed : 100 - weeklyRemaining),
                   totalValue: Double(weeklyTotal > 0 ? weeklyTotal : 100),
                   valueUnit: weeklyTotal > 0 ? "requests" : "percent", status: nil),
        ]
    }

    // MARK: - DeepSeek balance

    private static func fetchDeepSeek(key: String) async -> [TRRing] {
        guard let json = await getJSON("https://api.deepseek.com/user/balance",
                                      headers: ["Authorization": "Bearer \(key)"]) else { return [] }
        let infos = (json["balance_infos"] as? [[String: Any]]) ?? []
        let cny = infos.first(where: { ($0["currency"] as? String) == "CNY" }) ?? infos.first
        guard let balance = double(cny?["total_balance"]) else { return [] }
        let full = 100.0
        let used = max(0, full - balance)
        return [TRRing(id: "deepseek-balance", label: "DeepSeek", vendor: "deepseek", kind: "balance",
                       usedPercent: clamp(Int(used / full * 100)), remainingPercent: clamp(Int(balance / full * 100)),
                       remaining: balance, currency: "CNY",
                       resetsAt: nil, windowMins: nil, accent: "teal",
                       spentUsd: nil, budgetUsd: nil, usedValue: used, totalValue: full,
                       valueUnit: "CNY", status: nil)]
    }

    // MARK: - Moonshot / Kimi (best effort)

    private static func fetchMoonshot(key: String) async -> [TRRing] {
        guard let json = await getJSON("https://api.moonshot.cn/v1/users/me/balance",
                                      headers: ["Authorization": "Bearer \(key)"]) else { return [] }
        let d = (json["data"] as? [String: Any]) ?? json
        guard let balance = double(d["available_balance"] ?? d["balance"] ?? d["total_balance"]) else { return [] }
        let full = 100.0
        let used = max(0, full - balance)
        return [TRRing(id: "moonshot-balance", label: "Kimi", vendor: "moonshot", kind: "balance",
                       usedPercent: clamp(Int(used / full * 100)), remainingPercent: clamp(Int(balance / full * 100)),
                       remaining: balance, currency: "CNY",
                       resetsAt: nil, windowMins: nil, accent: "purple",
                       spentUsd: nil, budgetUsd: nil, usedValue: used, totalValue: full,
                       valueUnit: "CNY", status: nil)]
    }

    // MARK: - Zhipu / GLM

    private static func fetchZhipu(key: String) async -> [TRRing] {
        guard let json = await getJSON("https://open.bigmodel.cn/api/monitor/usage/quota/limit",
                                      headers: ["Authorization": "Bearer \(key)"]) else { return [] }
        let d = (json["data"] as? [String: Any]) ?? json
        // Coding-plan keys return rolling CREDIT_LIMIT windows; render as windows.
        if let limits = d["limits"] as? [[String: Any]], !limits.isEmpty {
            let now = Int(Date().timeIntervalSince1970)
            var rings: [TRRing] = []
            for entry in limits {
                guard let cap = double(entry["usage"] ?? entry["limit"] ?? entry["total"]), cap > 0,
                      let remaining = double(entry["remaining"] ?? entry["remaining_amount"]) else { continue }
                let used = max(0, cap - remaining)
                let resetMs = int(entry["nextResetTime"] ?? entry["next_reset_time"])
                let resetsAt = resetMs.map { $0 / 1000 }
                let unit = int(entry["unit"]) ?? 0
                let number = int(entry["number"]) ?? 1
                let unitMinutes = [1: 1, 2: 60, 3: 60, 4: 1440, 5: 43200, 6: 10080]
                let windowMins: Int
                if let m = unitMinutes[unit] { windowMins = m * number }
                else if let r = resetsAt { windowMins = max(1, (r - now) / 60) }
                else { windowMins = 300 }
                let rid: String
                let suffix: String
                let accent: String
                if windowMins <= 300 { rid = "zhipu-5h"; suffix = "5h"; accent = "red" }
                else if windowMins >= 10080 { rid = "zhipu-week"; suffix = "week"; accent = "indigo" }
                else { rid = "zhipu-w\(unit)-\(number)"; suffix = "\(number)u\(unit)"; accent = "red" }
                rings.append(TRRing(id: rid, label: "GLM \(suffix)", vendor: "zhipu", kind: "window",
                                    usedPercent: clamp(Int(used / cap * 100)), remainingPercent: nil,
                                    remaining: nil, currency: nil,
                                    resetsAt: resetsAt, windowMins: windowMins, accent: accent,
                                    spentUsd: nil, budgetUsd: nil,
                                    usedValue: used, totalValue: cap, valueUnit: "requests", status: nil))
            }
            if !rings.isEmpty { return rings }
        }
        guard let balance = double(d["balance"] ?? d["available_balance"] ?? d["total_balance"]) else { return [] }
        let full = 100.0
        let used = max(0, full - balance)
        return [TRRing(id: "zhipu-balance", label: "GLM", vendor: "zhipu", kind: "balance",
                       usedPercent: clamp(Int(used / full * 100)), remainingPercent: clamp(Int(balance / full * 100)),
                       remaining: balance, currency: "CNY",
                       resetsAt: nil, windowMins: nil, accent: "red",
                       spentUsd: nil, budgetUsd: nil, usedValue: used, totalValue: full,
                       valueUnit: "CNY", status: nil)]
    }

    // MARK: - Jina shared token pool

    private static func fetchJina(key: String) async -> [TRRing] {
        let host = "embeddings-dashboard-api.jinaai.cn"
        let encoded = key.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? key
        let url = "https://\(host)/api/v1/api_key/user?api_key=\(encoded)"
        guard let json = await getJSON(url, headers: [:]) else { return [] }
        let wallet = (json["wallet"] as? [String: Any]) ?? json
        guard let remaining = double(wallet["total_balance"] ?? wallet["trial_balance"]
                                     ?? wallet["balance"] ?? wallet["remaining_tokens"]) else { return [] }
        let total = double(wallet["total_amount"] ?? wallet["total_tokens"] ?? wallet["quota"])
        if let total, total > 0 {
            let used = max(0, total - remaining)
            return [TRRing(id: "jina-balance", label: "Jina", vendor: "jina", kind: "balance",
                           usedPercent: clamp(Int(used / total * 100)),
                           remainingPercent: clamp(Int(remaining / total * 100)),
                           remaining: remaining, currency: "tokens",
                           resetsAt: nil, windowMins: nil, accent: "teal",
                           spentUsd: nil, budgetUsd: nil, usedValue: used, totalValue: total,
                           valueUnit: "tokens", status: nil)]
        }
        return [TRRing(id: "jina-balance", label: "Jina", vendor: "jina", kind: "balance",
                       usedPercent: nil, remainingPercent: nil,
                       remaining: remaining, currency: "tokens",
                       resetsAt: nil, windowMins: nil, accent: "teal",
                       spentUsd: nil, budgetUsd: nil, usedValue: nil, totalValue: nil,
                       valueUnit: "tokens", status: nil)]
    }

    // MARK: - OpenAI admin spend (best effort; sums month-to-date USD)

    private static func fetchOpenAISpend(key: String) async -> [TRRing] {
        let monthlyBudget = 20.0
        let now = Date()
        let start = Calendar(identifier: .gregorian).date(from: Calendar(identifier: .gregorian)
            .dateComponents([.year, .month], from: now)) ?? now
        let startTs = Int(start.timeIntervalSince1970)
        let url = "https://api.openai.com/v1/organization/costs?start_time=\(startTs)&bucket_width=1d&limit=31"
        guard let json = await getJSON(url, headers: ["Authorization": "Bearer \(key)"]) else { return [] }
        var spent = 0.0
        for bucket in (json["data"] as? [[String: Any]]) ?? [] {
            for result in (bucket["results"] as? [[String: Any]]) ?? [] {
                if let amount = result["amount"] as? [String: Any],
                   (amount["currency"] as? String) == "usd" {
                    spent += double(amount["value"]) ?? 0
                }
            }
        }
        return [TRRing(id: "openai-api", label: "OpenAI API", vendor: "openai", kind: "budget",
                       usedPercent: clamp(Int(spent / monthlyBudget * 100)),
                       remainingPercent: clamp(Int(max(0, monthlyBudget - spent) / monthlyBudget * 100)),
                       remaining: nil, currency: "USD",
                       resetsAt: nil, windowMins: nil, accent: "green",
                       spentUsd: spent, budgetUsd: monthlyBudget, usedValue: spent, totalValue: monthlyBudget,
                       valueUnit: "USD", status: nil)]
    }

    private static func clamp(_ v: Int) -> Int { min(100, max(0, v)) }
}

/// Last fetched status, shared with the widget via the App Group defaults.
final class TRStatusCache {
    static let shared = TRStatusCache()
    private let defaults: UserDefaults
    private let key = "cachedStatus"

    init() {
        defaults = UserDefaults(suiteName: TRSettings.appGroup) ?? .standard
    }

    func store(_ status: TRStatus) {
        if let data = try? JSONEncoder().encode(status) {
            defaults.set(data, forKey: key)
        }
    }

    var cached: TRStatus? {
        guard let data = defaults.data(forKey: key) else { return nil }
        return try? JSONDecoder().decode(TRStatus.self, from: data)
    }
}
