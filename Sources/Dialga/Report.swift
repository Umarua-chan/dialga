import SwiftUI

func quotaPlanID(_ raw: String?) -> String {
    let plan = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
    return plan == "unknown" ? "" : plan
}

func quotaPlan(_ raw: String?) -> String? {
    let plan = quotaPlanID(raw)
    guard !plan.isEmpty else { return nil }
    return plan.hasPrefix("pro") ? "Pro" : plan.capitalized
}

struct UsageReport: Decodable {
    let generated_at: TimeInterval
    let activity: [Activity]
    let quota: [QuotaWindow]
    let quota_history: [CodexQuotaCycle]
    let scan_errors: [String]

    var warning: String? {
        if scan_errors.contains("codex_quota") { return "无法读取额度，请检查 Codex 记录" }
        if scan_errors.contains("codex_quota_history") { return "额度历史读写失败，请检查数据目录" }
        return nil
    }

    func active(at now: Date) -> [QuotaWindow] {
        // A cached snapshot can contain windows from different plans before collection finishes.
        let windows = quota.filter { $0.active(at: now) }
        return windows.filter { item in
            !windows.contains { other in
                other.window.hasPrefix("reserve_") == item.window.hasPrefix("reserve_")
                    && quotaPlan(other.plan) != nil && quotaPlan(other.plan) != quotaPlan(item.plan)
                    && (other.observed_at ?? 0) >= (item.observed_at ?? 0)
            }
        }
    }

    func menuQuota(preferred: String, at now: Date) -> QuotaWindow? {
        guard preferred != "tokens" else { return nil }
        let windows = active(at: now)
        return windows.first { $0.window == preferred } ?? windows.first { $0.window == "week" } ?? windows.first
    }
}

struct ModelUsage: Decodable {
    let model: String
    let tokens: Int

    static func distribution(_ rows: [Activity], language: AppLanguage = .chinese) -> [ModelUsage] {
        var totals = [String: Int]()
        for row in rows { totals[language.known(row.model), default: 0] += row.tokens }
        return totals.filter { $0.value > 0 }.map { ModelUsage(model: $0.key, tokens: $0.value) }
            .sorted { $0.tokens == $1.tokens ? $0.model < $1.model : $0.tokens > $1.tokens }
    }
}

struct QuotaWindow: Decodable {
    let window: String
    let status: String
    let used_percent: Double?
    let observed_at: TimeInterval?
    let start_at: TimeInterval?
    let resets_at: TimeInterval?
    let tokens: Int?
    let estimated: Bool
    let estimate_reason: String?
    let source: String?
    let plan: String?

    func active(at date: Date) -> Bool {
        let now = date.timeIntervalSince1970
        guard status == "observed", let used_percent, (0...100).contains(used_percent),
              let observed_at, let resets_at else { return false }
        return observed_at <= now && now < resets_at
    }
}

struct CodexQuotaCycle: Decodable, Identifiable {
    struct PlusEvidence: Decodable {
        let latest, complete: Bool
    }

    let id: String
    let window: String
    let start_at: TimeInterval
    let end_at: TimeInterval
    let resets_at: TimeInterval
    let observed_at: TimeInterval
    let used_percent: Double
    let tokens: Int?
    let window_tokens: Int?
    let models: [ModelUsage]
    let window_models: [ModelUsage]
    var efficiency: [QuotaSample]?
    var plans: [String]?
    let plan_key: String?
    let plus_evidence: PlusEvidence?
    let conflict: Bool?
    let source: String
    var plan: String?
    let estimate_reason: String?
    let account_verified: Bool
    let unverified_tokens: Int
    let reset_drift: Int
    let reanchored: Bool
    let overlap: Bool
    let retained: Bool
    let partial: Bool
    let gap_before: Int?

    var planIDs: Set<String> {
        Set((plans ?? []).map(quotaPlanID)).union([quotaPlanID(plan)])
    }

    func consumption(rates: [WeeklyRate] = WeeklyRate.verified) -> WeeklyConsumption? {
        guard WeeklyQuota.windows.contains(window), !partial, !overlap, conflict != true, account_verified,
              unverified_tokens == 0, planIDs.count == 1, (0...100).contains(used_percent),
              start_at <= observed_at, observed_at < end_at else { return nil }
        return WeeklyConsumption(plan: plan, window: window, start: start_at, end: observed_at,
                                 points: used_percent, rates: rates)
    }

    var efficiencyTokens: Int? {
        guard var tokens, tokens >= 0 else { return nil }
        for row in models where QuotaWeights.isAutoReview(row.model) {
            guard (0...tokens).contains(row.tokens) else { return nil }
            tokens -= row.tokens
        }
        return tokens
    }

    func tokensPerPoint(rates: [WeeklyRate] = WeeklyRate.verified) -> Double? {
        guard let tokens = efficiencyTokens, tokens > 0,
              let usage = consumption(rates: rates), usage.points > 0 else { return nil }
        let value = Double(tokens) / usage.points
        return value.isFinite ? value : nil
    }
}

struct QuotaUsage: Decodable {
    let tokens, input, read, cache_input: Int
}

struct QuotaSample {
    let stamp: TimeInterval
    let model: String
    var points: Double
    let byMode: [String: QuotaUsage]
    var plan: String?
    var inferred_plus: Bool?
    var start_at, end_at: TimeInterval?
}

extension QuotaSample: Decodable {
    private enum CodingKeys: String, CodingKey { case stamp, model, points, by_mode, mode, plan, inferred_plus, start_at, end_at }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        stamp = try values.decode(TimeInterval.self, forKey: .stamp)
        model = try values.decode(String.self, forKey: .model)
        points = try values.decode(Double.self, forKey: .points)
        plan = try values.decodeIfPresent(String.self, forKey: .plan)
        inferred_plus = try values.decodeIfPresent(Bool.self, forKey: .inferred_plus)
        start_at = try values.decodeIfPresent(TimeInterval.self, forKey: .start_at)
        end_at = try values.decodeIfPresent(TimeInterval.self, forKey: .end_at)
        if let usage = try values.decodeIfPresent([String: QuotaUsage].self, forKey: .by_mode) {
            byMode = usage
        } else {
            // 单档位快照将用量字段直接存放在读数上。
            byMode = [try values.decode(String.self, forKey: .mode): try QuotaUsage(from: decoder)]
        }
    }
}

struct QuotaTotals {
    let weights: QuotaWeights?
    private var complete = true
    var points = 0.0
    var tokens = 0, input = 0, read = 0, cacheInput = 0

    init(_ rows: [QuotaSample], weights: QuotaWeights?) {
        self.weights = weights
        for row in rows {
            points += row.points
            for (mode, usage) in row.byMode {
                tokens += usage.tokens
                input += usage.input
                read += usage.read
                cacheInput += usage.cache_input
                if (mode != "标准" && mode != "Fast") || usage.read < 0 || usage.read > usage.input
                    || usage.input > usage.tokens || usage.input != usage.cache_input {
                    complete = false
                }
            }
        }
    }

    var rate: Double { Double(tokens) / points }
    var weightedRate: Double? {
        guard let weights, complete, points > 0 else { return nil }
        let total = Double(input - read) * weights.input + Double(read) * weights.cached
            + Double(tokens - input) * weights.output
        let rate = total / points
        return rate.isFinite ? rate : nil
    }

    func rate(weighted: Bool) -> Double? { weighted ? weightedRate : rate }

    var hit: String {
        cacheInput > 0 ? (Double(read) / Double(cacheInput)).formatted(.percent.precision(.fractionLength(1))) : "—"
    }
}

struct QuotaEfficiency {
    let model: String
    let total: QuotaTotals
    let days: [(key: Date, value: QuotaTotals)]

    static func breakdown(_ rows: [QuotaSample], weights: [String: QuotaWeights], weighted: Bool = false) -> [Self] {
        let valid = rows.filter {
            !QuotaWeights.isAutoReview($0.model) && $0.points > 0 && $0.byMode.values.contains { $0.tokens > 0 }
        }
        return Dictionary(grouping: valid, by: \.model).map { model, samples in
            let row = QuotaWeights.modelID(model).flatMap { weights[$0] }
            let days = Dictionary(grouping: samples) {
                Calendar.current.startOfDay(for: Date(timeIntervalSince1970: $0.stamp))
            }.mapValues { QuotaTotals($0, weights: row) }.sorted { $0.key < $1.key }
            return Self(model: model, total: QuotaTotals(samples, weights: row), days: days)
        }.sorted {
            let lhs = $0.total.rate(weighted: weighted) ?? -1
            let rhs = $1.total.rate(weighted: weighted) ?? -1
            if lhs != rhs { return lhs > rhs }
            return $0.model < $1.model
        }
    }
}

struct Activity: Decodable {
    let hour: TimeInterval
    let last_at: TimeInterval?
    let session, project, model, effort, requested: String
    let workspace, cwd: String?
    let tokens: Int
    let input, output, reasoning, read, cache_input, requests, cache_samples, reasoning_samples: Int?
    let perf: [String: Timing]?
    let ttft_ms: [Int]?
    let retained: Bool?
    let discontinuous: Bool?

    var date: Date { Date(timeIntervalSince1970: hour) }
    var workspacePath: String { workspace ?? project }

    var mode: String {
        switch requested.lowercased() {
        case "priority", "fast": return "Fast"
        case "default", "standard": return "标准"
        case "", "unknown", "auto": return "未知"
        default: return requested
        }
    }
}

struct UsageGroup: Hashable {
    let model, effort, requested: String

    static func breakdown(_ rows: [Activity], language: AppLanguage = .chinese) -> [(key: UsageGroup, value: Metrics)] {
        Dictionary(grouping: rows) { row in
            UsageGroup(model: language.known(row.model), effort: language.known(row.effort), requested: language.tier(row.mode))
        }.mapValues(Metrics.init).sorted {
            if $0.value.tokens != $1.value.tokens { return $0.value.tokens > $1.value.tokens }
            let (a, b) = ($0.key, $1.key)
            return (a.model, a.effort, a.requested) < (b.model, b.effort, b.requested)
        }
    }
}

struct Timing: Decodable {
    var o = 0
    var g = 0.0
    var n = 0

    mutating func add(_ timing: Timing?) {
        guard let timing else { return }
        o += timing.o
        g += timing.g
        n += timing.n
    }

    var rate: Double? { g > 0 && n > 0 ? Double(o) / g : nil }
    var display: String { rate.map { String(format: "%.1f", $0) } ?? "—" }
    func detail(_ language: AppLanguage) -> String {
        guard n > 0 else { return language.text("缺少计时样本") }
        return language.text("请求 %@ · %@ 输出 Token / %@ 秒", n.formatted(), o.formatted(), String(format: "%.2f", g))
    }
}

struct Metrics {
    var tokens = 0, input = 0, output = 0, read = 0, cacheInput = 0, reasoning = 0
    var requests = 0, cacheSamples = 0, reasoningSamples = 0, retained = 0
    var generation = Timing(), elapsed = Timing()
    let ttft: Double?
    let ttftCount: Int

    init(_ rows: [Activity]) {
        var delays = [Int]()
        for row in rows {
            tokens += row.tokens
            input += row.input ?? 0
            output += row.output ?? 0
            read += row.read ?? 0
            cacheInput += row.cache_input ?? 0
            reasoning += row.reasoning ?? 0
            requests += row.requests ?? 0
            cacheSamples += row.cache_samples ?? 0
            reasoningSamples += row.reasoning_samples ?? 0
            if row.retained == true { retained += row.tokens }
            generation.add(row.perf?["generation"])
            elapsed.add(row.perf?["elapsed"])
            if let samples = row.ttft_ms { delays.append(contentsOf: samples.filter { $0 >= 0 }) }
        }
        delays.sort()
        ttftCount = delays.count
        ttft = delays.isEmpty ? nil :
            (Double(delays[(delays.count - 1) / 2]) + Double(delays[delays.count / 2])) / 2000
    }

    var ttftDisplay: String { ttft.map(Self.delayText) ?? "—" }
    static func delayText(_ seconds: Double) -> String {
        seconds < 1 ? String(format: "%.0f ms", seconds * 1000) : String(format: "%.2f s", seconds)
    }

    func ttftHelp(_ language: AppLanguage) -> String {
        ttftCount == 0 ? language.text("没有已完成回合的首字计时") : language.text("Codex 首字延迟中位数 · 回合数 %@", ttftCount.formatted())
    }
    func generationHelp(_ language: AppLanguage) -> String { language.text("从首次推理或回复开始计时，输出含推理 Token · ") + generation.detail(language) }
    func elapsedHelp(_ language: AppLanguage) -> String { language.text("仅统计缺少首次输出时间的请求，耗时含等待 · ") + elapsed.detail(language) }

    var hitRate: Double? { cacheInput > 0 ? Double(read) / Double(cacheInput) : nil }
    var hit: String { hitRate?.formatted(.percent.precision(.fractionLength(1))) ?? "—" }

    func cacheHelp(_ language: AppLanguage) -> String {
        language.text("%@ / %@ 输入 Token · 缓存记录 %@ / %@", read.formatted(), cacheInput.formatted(), cacheSamples.formatted(), requests.formatted())
    }
}

enum UsageMetric: String, CaseIterable {
    case tokens = "Token", input = "输入", output = "输出", reasoning = "推理", read = "缓存读"
    case cache = "命中率", ttft = "TTFT", generation = "输出 t/s", elapsed = "含等待 t/s"

    func value(_ metrics: Metrics) -> Double? {
        switch self {
        case .tokens: return Double(metrics.tokens)
        case .input: return metrics.requests > 0 ? Double(metrics.input) : nil
        case .output: return metrics.requests > 0 ? Double(metrics.output) : nil
        case .reasoning: return metrics.reasoningSamples > 0 ? Double(metrics.reasoning) : nil
        case .read: return metrics.cacheSamples > 0 ? Double(metrics.read) : nil
        case .cache: return metrics.hitRate.map { $0 * 100 }
        case .ttft: return metrics.ttft
        case .generation: return metrics.generation.rate
        case .elapsed: return metrics.elapsed.rate
        }
    }

    func sorted(_ groups: [String: Metrics], descending: Bool) -> [(key: String, value: Metrics)] {
        groups.sorted { lhs, rhs in
            let a = value(lhs.value), b = value(rhs.value)
            if a == b { return lhs.key < rhs.key }
            guard let a, let b else { return a != nil }
            return descending ? a > b : a < b
        }
    }
}

enum Period: String, CaseIterable {
    case today = "今日", week = "近 7 天", month = "近 30 天", all = "全部", day = "指定日"

    func rows(_ rows: [Activity], day: Date = .now, now: Date = .now) -> [Activity] {
        if self == .all { return rows }
        let calendar = Calendar.current
        let end = calendar.startOfDay(for: self == .day ? day : now)
        let length = self == .month ? 30 : self == .week ? 7 : 1
        let start = calendar.date(byAdding: .day, value: 1 - length, to: end)!
        let next = calendar.date(byAdding: .day, value: 1, to: end)!
        return rows.filter { $0.date >= start && $0.date < next }
    }
}

func quotaRateText(_ value: Double?) -> String {
    value?.formatted(.number.notation(.compactName).precision(.significantDigits(1...4))
        .locale(Locale(identifier: "en_US"))) ?? "—"
}

func countText(_ value: Int) -> String {
    value.formatted(.number.notation(.compactName).precision(.significantDigits(1...4)).locale(Locale(identifier: "en_US")))
}

func percent(_ value: Double) -> String {
    (value / 100).formatted(.percent.precision(.fractionLength(0...2)))
}
