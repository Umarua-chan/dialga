import Foundation

enum WeeklyPlan: String, CaseIterable {
    case plus, prolite, pro, promax

    var title: String {
        switch self {
        case .plus: return "Plus"
        case .prolite: return "Pro 100"
        case .pro: return "Pro 200"
        case .promax: return "Pro 500"
        }
    }

    static func saved(in defaults: UserDefaults = .standard) -> [String: Self] {
        let values = defaults.dictionary(forKey: "weeklyPlans") ?? [:]
        return values.compactMapValues { ($0 as? String).flatMap(Self.init(rawValue:)) }
    }

    static func save(_ choices: [String: Self], in defaults: UserDefaults = .standard) {
        defaults.set(choices.isEmpty ? nil : choices.mapValues(\.rawValue), forKey: "weeklyPlans")
    }
}

extension CodexQuotaCycle {
    var planKey: String? {
        guard account_verified, WeeklyQuota.windows.contains(window), let plan_key, !plan_key.isEmpty else { return nil }
        return plan_key
    }

    func applying(_ choices: [String: WeeklyPlan]) -> Self {
        guard let planKey else { return self }
        let choice = choices[planKey]?.rawValue
        guard choice != nil || plus_evidence != nil else { return self }
        var known = planIDs
        guard known.remove("") != nil else { return self }
        var cycle = self
        if quotaPlanID(plan).isEmpty {
            cycle.plan = choice ?? (plus_evidence?.latest == true ? "plus" : plan)
        }
        var resolved = known.union([choice ?? "plus"])
        if choice == nil && plus_evidence?.complete != true { resolved.insert("") }
        cycle.plans = resolved.sorted()
        cycle.efficiency = efficiency?.compactMap { sample in
            // A mixed legacy sample has no interval to identify its plan.
            if !known.isEmpty && sample.start_at == nil && sample.end_at == nil { return nil }
            var result = sample
            if quotaPlanID(sample.plan).isEmpty {
                result.plan = choice ?? (sample.inferred_plus == true ? "plus" : sample.plan)
            }
            return result
        }
        return cycle
    }
}

struct WeeklyRate {
    let window, plan: String
    let period: Range<TimeInterval>
    let multiplier: Double

    // The published Pro tier names do not establish dated weekly ratios to Plus.
    static let verified = WeeklyQuota.windows.map {
        Self(window: $0, plan: "plus", period: 0..<TimeInterval.infinity, multiplier: 1)
    }
}

enum WeeklyUnit: Hashable {
    case plus
    case native(String)

    func label(_ language: AppLanguage) -> String {
        switch self {
        case .plus: return language.text("Plus 周等效")
        case .native(let plan):
            return language.text("%@ 原生周额度", quotaPlan(plan) ?? language.text("未知套餐"))
        }
    }
}

struct WeeklyConsumption {
    let unit: WeeklyUnit
    let multiplier: Double?
    let points: Double

    init(plan raw: String?, window: String, start: TimeInterval, end: TimeInterval,
         points: Double, rates: [WeeklyRate]) {
        let plan = quotaPlanID(raw)
        let matches = rates.filter {
            $0.window == window && $0.plan == plan && $0.period.lowerBound <= end && $0.period.upperBound > start
        }
        if !plan.isEmpty, matches.count == 1, let rate = matches.first,
           rate.period.contains(start), rate.period.contains(end),
           rate.multiplier > 0, rate.multiplier.isFinite, (points * rate.multiplier).isFinite {
            unit = .plus
            multiplier = rate.multiplier
            self.points = points * rate.multiplier
        } else {
            unit = .native(plan)
            multiplier = nil
            self.points = points
        }
    }
}

struct WeeklyQuota {
    static let windows = ["week", "reserve_week"]
    let pools: [String]
    let window: String
    let live: QuotaWindow?
    let liveCycleID: String?
    let liveUsage: WeeklyConsumption?
    let plans: [String]
    let plan: String?
    let history: [CodexQuotaCycle]
    let editableKeys: Set<String>
    let sections: [(unit: WeeklyUnit, samples: [QuotaSample])]

    var hasUnknown: Bool { plans.contains("") }

    func assigning(_ plan: WeeklyPlan?, to keys: Set<String>, in choices: [String: WeeklyPlan]) -> [String: WeeklyPlan] {
        var updated = choices
        for key in keys.intersection(editableKeys) { updated[key] = plan }
        return updated
    }

    func heading(for unit: WeeklyUnit, language: AppLanguage) -> String {
        let title = unit.label(language)
        let sameName = sections.map(\.unit).filter { $0.label(language) == title }
        guard sameName.count > 1, let index = sameName.firstIndex(of: unit) else { return title }
        return title + " · " + language.text("第 %@ 组", String(index + 1))
    }

    init(_ report: UsageReport, pool: String = "week", plan requested: String? = nil, choices: [String: WeeklyPlan] = [:],
         at now: Date = .now, rates: [WeeklyRate] = WeeklyRate.verified) {
        let active = report.active(at: now)
        let pools = Self.windows.filter { name in
            active.contains { $0.window == name } || report.quota_history.contains { $0.window == name }
        }
        let preferred = pool.hasPrefix("reserve_") ? "reserve_week" : "week"
        let window = pools.contains(preferred) ? preferred : (pools.first ?? "week")
        self.pools = pools
        self.window = window
        let live = active.first { $0.window == window }
        self.live = live
        let originals = report.quota_history.filter { $0.window == window }
        liveCycleID = live.flatMap { reading in
            originals.first { $0.resets_at == reading.resets_at && quotaPlanID($0.plan) == quotaPlanID(reading.plan) }?.id
        }
        if let live, let start = live.start_at, let end = live.observed_at, let used = live.used_percent {
            let usage = WeeklyConsumption(plan: live.plan, window: window, start: start, end: end,
                                          points: used, rates: rates)
            let current = originals.first {
                $0.resets_at == live.resets_at && $0.observed_at == end && $0.used_percent == used
                    && quotaPlanID($0.plan) == quotaPlanID(live.plan)
            }
            liveUsage = usage.multiplier == nil ? usage : current?.consumption(rates: rates)
        } else {
            liveUsage = nil
        }
        let cycles = originals.map { $0.applying(choices) }
        let options = Set(cycles.flatMap { $0.planIDs.map { quotaPlan($0) ?? "" } })
        let selected = requested.flatMap { options.contains($0) ? $0 : nil }
        plans = options.sorted()
        plan = selected
        func matches(_ raw: String?) -> Bool { selected == nil || (quotaPlan(raw) ?? "") == selected }
        history = cycles.filter { $0.planIDs.contains(where: matches) }
        let editable = Set(originals.filter { $0.planIDs.contains("") }.compactMap(\.planKey))
        editableKeys = editable.intersection(history.compactMap(\.planKey))

        var groups: [WeeklyUnit: [QuotaSample]] = [:]
        for cycle in history {
            guard !cycle.partial, cycle.account_verified, cycle.unverified_tokens == 0 else { continue }
            for var sample in cycle.efficiency ?? [] where !QuotaWeights.isAutoReview(sample.model) {
                let legacy = sample.start_at == nil && sample.end_at == nil
                if legacy && (cycle.overlap || cycle.conflict == true || cycle.planIDs.count > 1) { continue }
                let raw = legacy ? cycle.plan : sample.plan
                let start = sample.start_at ?? cycle.start_at
                let end = sample.end_at ?? cycle.observed_at
                guard matches(raw), (0...100).contains(sample.points), sample.points > 0,
                      start >= cycle.start_at, start <= sample.stamp, sample.stamp <= end,
                      end <= cycle.observed_at, end < cycle.end_at else { continue }
                let usage = WeeklyConsumption(plan: raw, window: window, start: start, end: end,
                                              points: sample.points, rates: rates)
                sample.points = usage.points
                groups[usage.unit, default: []].append(sample)
            }
        }
        sections = groups.map { (unit: $0.key, samples: $0.value) }.sorted {
            switch ($0.unit, $1.unit) {
            case (.plus, .native): return true
            case let (.native(a), .native(b)): return !a.isEmpty && (b.isEmpty || a < b)
            default: return false
            }
        }
    }
}
