import XCTest
@testable import Dialga

final class WeeklyQuotaTests: XCTestCase {
    private func cycle(_ plan: String, window: String = "week", day: Int = 0, used: Double = 2,
                       tokens: Int = 100, legacy: Bool = false, inferred: Bool = false,
                       changes: [String: Any] = [:]) throws -> CodexQuotaCycle {
        let start = 1_700_000_000 + day * 604800
        var sample: [String: Any] = [
            "stamp": start + 20, "model": "gpt-6.3-astra", "points": used,
            "mode": "标准", "tokens": tokens, "input": tokens, "read": tokens / 2, "cache_input": tokens
        ]
        if !legacy {
            sample["plan"] = plan
            sample["start_at"] = start + 10
            sample["end_at"] = start + 30
        }
        if inferred { sample["inferred_plus"] = true }
        var row: [String: Any] = [
            "id": "\(window):\(start)", "window": window, "start_at": start, "end_at": start + 604800,
            "resets_at": start + 604800, "observed_at": start + 30, "used_percent": used,
            "tokens": tokens, "window_tokens": tokens + 900, "models": [], "window_models": [],
            "efficiency": [sample], "source": "rollout", "plan": plan,
            "account_verified": true, "unverified_tokens": 0, "reset_drift": 0,
            "reanchored": false, "overlap": false, "retained": false, "partial": false
        ]
        if inferred { row["plus_evidence"] = ["complete": true, "latest": true] }
        row.merge(changes) { _, new in new }
        return try JSONDecoder().decode(CodexQuotaCycle.self, from: JSONSerialization.data(withJSONObject: row))
    }

    private func report(_ cycles: [CodexQuotaCycle]) -> UsageReport {
        let windows = cycles.map {
            QuotaWindow(window: $0.window, status: "observed", used_percent: $0.used_percent,
                        observed_at: $0.observed_at, start_at: $0.start_at, resets_at: $0.resets_at,
                        tokens: $0.tokens, estimated: false, estimate_reason: nil, source: $0.source, plan: $0.plan)
        }
        return UsageReport(generated_at: 0, activity: [], quota: windows, quota_history: cycles, scan_errors: [])
    }

    func testWeightsRegisterFromHistoryAndRefreshBeforeOpeningSettings() throws {
        let domain = "com.umaru.dialga.tests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let preview = "gpt-6.3-astra-preview"
        let history = try cycle("plus", changes: [
            "models": [["model": "paired", "tokens": 100]],
            "window_models": [["model": "whole-window", "tokens": 100], ["model": "unknown", "tokens": 10]],
            "efficiency": [["stamp": 1_700_000_020, "model": preview, "points": 2, "mode": "Fast",
                            "input": 80, "tokens": 100, "read": 50, "cache_input": 80]]
        ])
        let first = report([history])
        let store = ReportStore(report: first, defaults: defaults)
        XCTAssertEqual(store.weights.count, QuotaWeights.official.count + 3)
        for model in ["paired", "whole-window", preview] {
            XCTAssertEqual(store.weights[model], QuotaWeights(input: 1, cached: 0.1, output: 5))
            XCTAssertEqual(store.weights[model]?.source(for: model), "Dialga 默认")
        }
        XCTAssertEqual(QuotaWeights.saved(in: defaults), store.weights)
        let samples = try XCTUnwrap(WeeklyQuota(first).sections.first?.samples)
        XCTAssertEqual(QuotaEfficiency.breakdown(samples, weights: store.weights).first?.total.weightedRate, 67.5)

        store.saveWeight("0.2", for: preview, field: \.cached)
        let next = try cycle("plus", day: 1, changes: [
            "efficiency": [["stamp": 1_700_604_820, "model": "new", "points": 1, "mode": "标准",
                            "input": 100, "tokens": 100, "read": 20, "cache_input": 100]],
            "models": [["model": " OPENAI/GPT-6.3-ASTRA-PREVIEW ", "tokens": 2]]
        ])
        store.accept(report([next, history]))
        store.accept(report([next, history]))
        let refreshed = try XCTUnwrap(store.report)
        let rows = try XCTUnwrap(WeeklyQuota(refreshed).sections.first?.samples)
        let results = QuotaEfficiency.breakdown(rows, weights: store.weights, weighted: true)
        XCTAssertEqual(store.weights.count, QuotaWeights.official.count + 4)
        XCTAssertEqual(results.map(\.model), ["new", preview])
        XCTAssertEqual(results.compactMap(\.total.weightedRate), [82, 70])
        XCTAssertEqual(store.weights[preview]?.source(for: preview), "自定义")
        XCTAssertEqual(store.weights["gpt-6.3-astra"]?.cached, 0.05)
        let reopened = ReportStore(report: nil, defaults: try XCTUnwrap(UserDefaults(suiteName: domain)))
        XCTAssertEqual(reopened.weights, store.weights)
        reopened.accept(first)
        XCTAssertEqual(reopened.weights, store.weights)
    }

    func testAutoReviewExcludedFromCachedWeightsAndEfficiencyOnly() throws {
        let domain = "com.umaru.dialga.tests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let review = "codex-auto-review", alias = " OpenAI/CODEX-AUTO-REVIEW ", other = review + "-preview"
        let custom = ["input": 2, "cached": 0, "output": 7]
        defaults.set([review: custom, alias: custom, other: custom], forKey: "modelWeights")
        let rows = [["model": alias, "tokens": 70], ["model": other, "tokens": 30]]
        let cycle = try cycle("plus", changes: [
            "models": rows, "window_models": rows,
            "efficiency": [review, other].map { model in
                ["model": model, "stamp": 1_700_000_020, "points": 1, "mode": "Fast",
                 "input": 30, "tokens": 30, "read": 0, "cache_input": 30] as [String: Any]
            }
        ])
        let cached = report([cycle])
        let store = ReportStore(report: cached, defaults: defaults)
        XCTAssertEqual(defaults.dictionary(forKey: "modelWeights") as? [String: [String: Int]], [other: custom])
        let samples = try XCTUnwrap(cycle.efficiency)
        XCTAssertEqual(QuotaEfficiency.breakdown(samples, weights: store.weights).map(\.model), [other])
        let weekly = WeeklyQuota(cached)
        XCTAssertEqual(weekly.sections.first?.samples.map(\.model), [other])
        XCTAssertEqual(cycle.tokensPerPoint(), 15)
        XCTAssertEqual(cycle.tokens, 100)
        XCTAssertEqual(cycle.used_percent, 2)
        var only = cycle
        only.efficiency = [samples[0]]
        XCTAssertTrue(WeeklyQuota(report([only])).sections.isEmpty)
        store.accept(cached)
        store.saveWeight("3", for: review, field: \.input)
        store.saveWeight("4", for: other, field: \.input)
        let reopened = ReportStore(report: cached, defaults: defaults)
        XCTAssertEqual(reopened.weights, store.weights)
        XCTAssertEqual(reopened.weights.count, QuotaWeights.official.count + 1)
        XCTAssertEqual(reopened.weights[other], QuotaWeights(input: 4, cached: 0, output: 7))
        XCTAssertNil(reopened.weights[review])
        XCTAssertEqual(QuotaEfficiency.breakdown(samples, weights: reopened.weights, weighted: true)
            .first?.days.first?.value.weightedRate, 120)
    }

    func testPlanSelectionSurvivesRelaunchAndRestoresWithoutChangingLiveQuota() throws {
        let domain = "com.umaru.dialga.tests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        defaults.set("5h", forKey: "menuMetric")
        defaults.set(["invalid": "pro5x", "wrong": 1], forKey: "weeklyPlans")
        XCTAssertTrue(WeeklyPlan.saved(in: defaults).isEmpty)
        let row = try cycle("", changes: ["plan_key": "a", "plan": NSNull(), "plans": [""]])
        let other = try cycle("", day: 1, changes: ["plan_key": "b"])
        let data = report([row, other, try cycle("", window: "5h")])
        let now = Date(timeIntervalSince1970: row.observed_at)
        XCTAssertEqual(WeeklyPlan.allCases.map(\.title), ["Plus", "Pro 100", "Pro 200", "Pro 500"])
        var choices = ["b": WeeklyPlan.pro]
        for choice in WeeklyPlan.allCases.map(Optional.some) + [nil] {
            choices["a"] = choice
            WeeklyPlan.save(choices, in: defaults)
            let reopened = try XCTUnwrap(UserDefaults(suiteName: domain))
            let saved = WeeklyPlan.saved(in: reopened)
            XCTAssertEqual(saved, choices)
            let page = WeeklyQuota(data, choices: saved, at: now)
            let expected: WeeklyUnit = choice == .plus ? .plus : .native(choice?.rawValue ?? "")
            let first = try XCTUnwrap(page.history.first)
            XCTAssertEqual(first.plan, choice?.rawValue)
            XCTAssertEqual(first.consumption()?.unit, expected)
            XCTAssertEqual(first.tokensPerPoint(), 50)
            XCTAssertEqual(first.planKey, "a")
            XCTAssertEqual(page.history.last?.plan, "pro")
            XCTAssertEqual(page.sections.flatMap(\.samples).count, 2)
            XCTAssertNil(page.live?.plan)
            XCTAssertEqual(page.liveCycleID, row.id)
            XCTAssertEqual(page.liveUsage?.unit, .native(""))
            XCTAssertEqual(page.live?.used_percent, row.used_percent)
            XCTAssertEqual(page.live?.resets_at, row.resets_at)
            XCTAssertEqual(data.menuQuota(preferred: try XCTUnwrap(reopened.string(forKey: "menuMetric")), at: now)?.window, "5h")
            XCTAssertNil(data.quota_history.first?.plan)
            XCTAssertEqual(data.quota_history.first?.efficiency?.first?.plan, "")
        }
        XCTAssertEqual(defaults.dictionary(forKey: "weeklyPlans") as? [String: String], ["b": "pro"])
        WeeklyPlan.save([:], in: defaults)
        XCTAssertNil(defaults.object(forKey: "weeklyPlans"))
    }

    func testOfficialThenChoiceThenInferenceWithoutChangingLiveQuota() throws {
        let inferred = try cycle("", inferred: true, changes: ["plan_key": "auto"])
        let data = report([inferred, try cycle("", window: "5h")])
        let now = Date(timeIntervalSince1970: inferred.observed_at)
        let page = WeeklyQuota(data, plan: "", at: now)
        XCTAssertFalse(page.hasUnknown)
        XCTAssertNil(page.plan)
        XCTAssertEqual(page.plans, ["Plus"])
        XCTAssertEqual(page.editableKeys, ["auto"])
        XCTAssertEqual(page.history.first?.plan, "plus")
        XCTAssertEqual(page.history.first?.consumption()?.unit, .plus)
        XCTAssertEqual(page.sections.map(\.unit), [.plus])
        XCTAssertEqual(page.sections.first?.samples.first?.plan, "plus")
        XCTAssertEqual(data.quota_history.first?.plan, "")
        XCTAssertEqual(data.quota_history.first?.efficiency?.first?.plan, "")
        XCTAssertEqual(page.live?.plan, "")
        XCTAssertEqual(page.liveUsage?.unit, .native(""))
        XCTAssertEqual(data.menuQuota(preferred: "5h", at: now)?.window, "5h")
        let choices = page.assigning(.promax, to: ["auto"], in: [:])
        let corrected = WeeklyQuota(data, choices: choices, at: now)
        XCTAssertEqual(corrected.history.first?.plan, "promax")
        XCTAssertEqual(corrected.sections.map(\.unit), [.native("promax")])
        XCTAssertEqual(corrected.live?.plan, page.live?.plan)
        let restored = corrected.assigning(nil, to: ["auto"], in: choices)
        XCTAssertEqual(WeeklyQuota(data, choices: restored).sections.map(\.unit), [.plus])
        let official = try cycle("prolite", inferred: true, changes: ["plan_key": "auto"])
        let repaired = WeeklyQuota(report([official]), choices: choices)
        XCTAssertEqual(repaired.sections.map(\.unit), [.native("prolite")])
        XCTAssertTrue(repaired.editableKeys.isEmpty)
        for row in [try cycle("", inferred: true), try cycle("", inferred: true, changes: [
            "plan_key": "auto", "account_verified": false
        ])] {
            XCTAssertTrue(WeeklyQuota(report([row]), choices: choices).hasUnknown)
        }
    }

    func testBatchEditsOnlyVisibleEditableWeeksAndRestoresPersistedChoices() throws {
        let domain = "com.umaru.dialga.tests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let rows = try [cycle("", changes: ["plan_key": "a"]),
                        cycle("", day: 1, changes: ["plan_key": "b"]),
                        cycle("", day: 2, inferred: true, changes: ["plan_key": "c"]),
                        cycle("prolite", day: 3), cycle("", day: 4, changes: ["plan_key": "d"]),
                        cycle("", window: "reserve_week", changes: ["plan_key": "reserve"])]
        let data = report(rows)
        let initial: [String: WeeklyPlan] = ["d": .pro, "other-account": .plus, "reserve": .promax]
        let unknown = WeeklyQuota(data, plan: "", choices: initial)
        let stale: Set<String> = ["a", "b", "c", "d", "reserve", "other-account"]
        XCTAssertEqual(unknown.editableKeys, ["a", "b"])
        XCTAssertEqual(unknown.assigning(.plus, to: [], in: initial), initial)
        XCTAssertEqual(unknown.assigning(.plus, to: ["a"], in: initial).count, initial.count + 1)
        let applied = unknown.assigning(.prolite, to: stale, in: initial)
        XCTAssertEqual(applied, initial.merging(["a": .prolite, "b": .prolite]) { _, value in value })
        WeeklyPlan.save(applied, in: defaults)
        let saved = WeeklyPlan.saved(in: try XCTUnwrap(UserDefaults(suiteName: domain)))
        XCTAssertEqual(saved, applied)
        let page = WeeklyQuota(data, plan: "", choices: saved)
        XCTAssertNil(page.plan)
        XCTAssertFalse(page.hasUnknown)
        XCTAssertEqual(page.editableKeys, ["a", "b", "c", "d"])
        XCTAssertEqual(page.history.map(\.plan), ["prolite", "prolite", "plus", "prolite", "pro"])
        let other = WeeklyQuota(data, pool: "reserve_week", choices: saved)
        XCTAssertEqual(other.assigning(nil, to: page.editableKeys, in: saved), saved)
        let restored = page.assigning(nil, to: unknown.editableKeys, in: saved)
        WeeklyPlan.save(restored, in: defaults)
        XCTAssertEqual(WeeklyPlan.saved(in: defaults), initial)
        XCTAssertEqual(WeeklyQuota(data, plan: "", choices: restored).editableKeys, ["a", "b"])
        let readOnly = WeeklyQuota(report([try cycle(""), rows[3]]), plan: "")
        XCTAssertTrue(readOnly.hasUnknown)
        XCTAssertTrue(readOnly.editableKeys.isEmpty)
    }

    func testPartialInferenceInMixedWeekConservesEachIntervalAndTrend() throws {
        let start = 1_700_000_000
        let samples: [[String: Any]] = ["", "", "pro"].enumerated().map { index, plan in
            ["plan": plan, "inferred_plus": index != 1, "start_at": start + index * 10,
             "end_at": start + index * 10 + 10, "stamp": start + index * 10 + 5, "points": index + 1,
             "model": "gpt-6.3-astra", "mode": "标准", "input": 50, "tokens": 100, "read": 0, "cache_input": 50]
        }
        let mixed = try cycle("pro", used: 6, tokens: 300, changes: [
            "plan_key": "m", "plans": ["", "pro"], "efficiency": samples,
            "plus_evidence": ["complete": false, "latest": false]
        ])
        let data = report([mixed])
        let automatic = WeeklyQuota(data)
        XCTAssertEqual(automatic.plans, ["", "Plus", "Pro"])
        XCTAssertEqual(automatic.history.first?.efficiency?.map(\.plan), ["plus", "", "pro"])
        XCTAssertEqual(WeeklyQuota(data, plan: "").sections.first?.samples.map(\.points), [2])
        XCTAssertEqual(WeeklyQuota(data, plan: "Plus").sections.first?.samples.map(\.points), [1])
        let corrections = automatic.assigning(.promax, to: automatic.editableKeys, in: [:])
        let corrected = WeeklyQuota(data, choices: corrections)
        XCTAssertEqual(corrected.history.first?.efficiency?.map(\.plan), ["promax", "promax", "pro"])
        XCTAssertFalse(corrected.hasUnknown)
        for page in [automatic, corrected] {
            XCTAssertEqual(page.history.first?.plan, "pro")
            XCTAssertNil(page.history.first?.tokensPerPoint())
            XCTAssertEqual(page.sections.flatMap(\.samples).count, 3)
            let days = page.sections.flatMap { QuotaEfficiency.breakdown($0.samples, weights: QuotaWeights.official, weighted: true) }.flatMap(\.days)
            XCTAssertEqual(days.reduce(0) { $0 + $1.value.tokens }, 300)
            XCTAssertEqual(days.reduce(0) { $0 + $1.value.points }, 6)
            XCTAssertEqual(days.reduce(0) { $0 + ($1.value.weightedRate ?? 0) * $1.value.points }, 900)
        }
    }

    func testOnlyMissingIntervalsMoveBetweenPlansAndDailyTotalsAreConserved() throws {
        let start = 1_700_000_000
        let samples: [[String: Any]] = ["", "plus"].enumerated().map { i, plan in
            ["plan": plan, "start_at": start + i * 15, "end_at": start + i * 15 + 10,
             "stamp": start + i * 15 + 5, "points": i + 1, "model": "gpt-6.3-astra",
             "by_mode": ["Fast": ["input": 50, "tokens": 100, "read": 0, "cache_input": 50]]]
        }
        let row = try cycle("plus", used: 3, tokens: 200, changes: [
            "plan_key": "mixed", "plans": ["", "plus"], "efficiency": samples
        ])
        let data = report([row, try cycle("unknown", day: 1, changes: ["plan_key": "other"])])
        for choice in WeeklyPlan.allCases.map(Optional.some) + [nil] {
            var saved: [String: WeeklyPlan] = [:]
            saved["mixed"] = choice
            let page = WeeklyQuota(data, choices: saved)
            let edited = try XCTUnwrap(page.history.first)
            XCTAssertEqual(edited.plan, "plus")
            XCTAssertEqual(edited.planKey, "mixed")
            XCTAssertEqual(edited.efficiency?.map(\.plan), [choice?.rawValue ?? "", "plus"])
            XCTAssertEqual(edited.planIDs, ["plus", choice?.rawValue ?? ""])
            XCTAssertEqual(edited.plans?.count, edited.planIDs.count)
            XCTAssertEqual(edited.tokensPerPoint(), choice == .plus ? 200.0 / 3 : nil)
            XCTAssertEqual(page.sections.flatMap(\.samples).count, 3)
            for weighted in [false, true] {
                let groups = page.sections.flatMap { QuotaEfficiency.breakdown($0.samples, weights: QuotaWeights.official, weighted: weighted) }
                XCTAssertEqual(groups.reduce(0) { $0 + $1.total.tokens }, 300)
                XCTAssertEqual(groups.reduce(0) { $0 + $1.total.points }, 5)
                XCTAssertEqual(groups.flatMap(\.days).reduce(0) { $0 + $1.value.tokens }, 300)
                XCTAssertEqual(groups.flatMap(\.days).reduce(0) { $0 + $1.value.points }, 5)
            }
            let plus = WeeklyQuota(data, plan: "Plus", choices: saved)
            let totals = try XCTUnwrap(QuotaEfficiency.breakdown(plus.sections[0].samples, weights: QuotaWeights.official).first)
            XCTAssertEqual(totals.total.rate, choice == .plus ? 200.0 / 3 : 50)
            XCTAssertEqual(totals.total.weightedRate, choice == .plus ? 200 : 150)
            XCTAssertEqual(totals.days.first?.value.weightedRate, totals.total.weightedRate)
            let unknown = WeeklyQuota(data, plan: "", choices: saved)
            XCTAssertEqual(unknown.history.count, choice == nil ? 2 : 1)
            if let choice, choice != .plus {
                let pro = WeeklyQuota(data, plan: "Pro", choices: saved)
                XCTAssertEqual(pro.history.map(\.id), [row.id])
                XCTAssertEqual(pro.sections.map(\.unit), [.native(choice.rawValue)])
                XCTAssertEqual(pro.sections.first?.samples.map(\.points), [1])
            }
        }
    }

    func testPlanChoiceCannotChangeKnownReadingsOrLeakAcrossScopes() throws {
        let saved: [String: WeeklyPlan] = ["first": .promax]
        let reserve = try cycle("", window: "reserve_week", changes: ["plan_key": "reserve"])
        let other = try cycle("", changes: ["plan_key": "another-account"])
        XCTAssertEqual(WeeklyQuota(report([other, reserve]), choices: saved).sections.map(\.unit), [.native("")])
        XCTAssertEqual(WeeklyQuota(report([reserve]), choices: saved).sections.map(\.unit), [.native("")])
        for row in [try cycle(""), try cycle("", changes: ["plan_key": ""]),
                    try cycle("", changes: ["plan_key": "first", "account_verified": false]),
                    try cycle("", window: "5h", changes: ["plan_key": "first"])] {
            XCTAssertNil(row.planKey)
            XCTAssertEqual(row.applying(saved).plan, "")
        }
        let repaired = try cycle("prolite", changes: ["plan_key": "first"])
        XCTAssertEqual(WeeklyQuota(report([repaired]), choices: saved).sections.map(\.unit), [.native("prolite")])
        let legacy = try cycle("", legacy: true, changes: ["plan_key": "first", "plans": ["", "promax"]])
        XCTAssertTrue(WeeklyQuota(report([legacy]), choices: saved).sections.isEmpty)
    }

    func testMixedRatesUseRatioOfSumsForRawWeightedAndDays() throws {
        let plus = try cycle(" Plus ", used: 2, tokens: 200)
        let first = try cycle("ProLite", day: 1, used: 1.5, tokens: 400)
        let second = try cycle("prolite", day: 2, used: 2, tokens: 600)
        // Synthetic rates exercise both sides of an effective-date boundary.
        let rates = WeeklyRate.verified + [
            WeeklyRate(window: "week", plan: "prolite", period: first.start_at..<second.start_at, multiplier: 3),
            WeeklyRate(window: "week", plan: "prolite", period: second.start_at..<second.end_at, multiplier: 4)
        ]
        let data = report([second, first, plus])
        let combined = WeeklyQuota(data, at: Date(timeIntervalSince1970: second.observed_at), rates: rates)
        XCTAssertEqual(combined.sections.map(\.unit), [.plus])
        let result = try XCTUnwrap(QuotaEfficiency.breakdown(combined.sections[0].samples, weights: QuotaWeights.official, weighted: true).first)
        XCTAssertEqual(result.days.map(\.value.points), [2, 4.5, 8])
        XCTAssertEqual(result.total.rate, 1200 / 14.5)
        XCTAssertEqual(result.total.weightedRate, 630 / 14.5)
        XCTAssertEqual(result.days.compactMap(\.value.weightedRate), [52.5, 210 / 4.5, 315 / 8.0])
        XCTAssertEqual(second.consumption(rates: rates)?.points, 8)
        XCTAssertEqual(second.tokensPerPoint(rates: rates), 75)
        XCTAssertEqual(first.tokensPerPoint(rates: rates), 400 / 4.5)
        XCTAssertEqual(quotaRateText(first.tokensPerPoint(rates: rates)), "88.89")
        XCTAssertEqual(combined.liveUsage?.points, 8)
        XCTAssertEqual(combined.liveUsage?.multiplier, 4)
        XCTAssertEqual(combined.live?.used_percent, 2)
        XCTAssertEqual(combined.live?.resets_at, second.resets_at)
        XCTAssertEqual(second.window_tokens, 1500)
        XCTAssertEqual(second.efficiency?.first?.points, 2)
        let pro = WeeklyQuota(data, plan: "Pro", rates: rates)
        XCTAssertEqual(pro.history.count, 2)
        XCTAssertEqual(pro.sections.first?.samples.map(\.points), [8, 4.5])
    }

    func testUnknownTiersStayNativeAndSeparateFromPlus() throws {
        let cycles = try ["plus", "PROlite", "pro", "proMax", "Pro-20x", "unknown"].enumerated().map {
            try cycle($0.element, day: $0.offset, legacy: true)
        }
        let data = report(cycles)
        let weekly = WeeklyQuota(data)
        XCTAssertEqual(weekly.plans, ["", "Plus", "Pro"])
        XCTAssertEqual(weekly.sections.map(\.unit), [.plus, .native("pro"), .native("pro-20x"),
                                                     .native("prolite"), .native("promax"), .native("")])
        for cycle in cycles.dropFirst() {
            XCTAssertNil(cycle.consumption()?.multiplier)
            XCTAssertEqual(cycle.tokensPerPoint(), 50)
        }
        let native = WeeklyQuota(data, plan: "Pro", at: Date(timeIntervalSince1970: cycles[1].observed_at))
        XCTAssertEqual(native.liveUsage?.unit, .native("prolite"))
        XCTAssertNil(native.liveUsage?.multiplier)
        XCTAssertEqual(native.sections.count, 4)
        XCTAssertEqual(Set(native.sections.map { native.heading(for: $0.unit, language: .english) }).count, 4)
        XCTAssertEqual(Set(native.sections.map { native.heading(for: $0.unit, language: .chinese) }).count, 4)
        XCTAssertEqual(WeeklyQuota(data, plan: "").sections.map(\.unit), [.native("")])
        XCTAssertEqual(WeeklyUnit.native("prolite").label(.english), "Pro native weekly quota")
        XCTAssertEqual(WeeklyUnit.native("prolite").label(.chinese), "Pro 原生周额度")
        XCTAssertEqual(WeeklyUnit.plus.label(.english), "Plus weekly equivalent")
        XCTAssertEqual(WeeklyUnit.plus.label(.chinese), "Plus 周等效")
    }

    func testAmbiguousOrPartialRateCoverageDoesNotConvert() throws {
        let c = try cycle("pro")
        let rule = WeeklyRate(window: "week", plan: "pro", period: (c.start_at + 5)..<c.end_at, multiplier: 3)
        XCTAssertNil(c.consumption(rates: [rule])?.multiplier)
        XCTAssertEqual(WeeklyQuota(report([c]), rates: [rule]).sections.first?.samples.first?.points, 6)
        let expired = WeeklyRate(window: "week", plan: "pro", period: c.start_at..<c.observed_at, multiplier: 3)
        for rates in [[expired], [rule, rule], [rule, expired]] {
            XCTAssertEqual(WeeklyQuota(report([c]), rates: rates).sections.map(\.unit), [.native("pro")])
        }
        for multiplier in [0, -1, Double.nan, .infinity] {
            let wrong = WeeklyRate(window: "week", plan: "pro", period: c.start_at..<c.end_at, multiplier: multiplier)
            XCTAssertNil(c.consumption(rates: [wrong])?.multiplier)
        }
        let reserve = try cycle("pro", window: "reserve_week")
        XCTAssertEqual(WeeklyQuota(report([reserve]), rates: [rule]).sections.map(\.unit), [.native("pro")])
    }

    func testOnlyWeeklyPoolsRemainAndMenuKeepsItsPreference() throws {
        let windows = try ["5h", "week", "reserve_5h", "reserve_week"].map { try cycle("plus", window: $0) }
        let data = report(windows)
        let now = Date(timeIntervalSince1970: windows[0].observed_at)
        for (old, current) in [("5h", "week"), ("reserve_5h", "reserve_week")] {
            let page = WeeklyQuota(data, pool: old, at: now)
            XCTAssertEqual(page.pools, ["week", "reserve_week"])
            XCTAssertEqual(page.window, current)
            XCTAssertEqual(page.live?.window, current)
            XCTAssertEqual(page.history.map(\.window), [current])
            XCTAssertEqual(page.sections.first?.samples.count, 1)
        }
        let short = WeeklyQuota(report([windows[0], windows[2]]), at: now)
        XCTAssertNil(short.live)
        XCTAssertTrue(short.history.isEmpty && short.sections.isEmpty && short.pools.isEmpty)
        XCTAssertNil(windows[0].tokensPerPoint())
        XCTAssertEqual(data.menuQuota(preferred: "5h", at: now)?.window, "5h")
        XCTAssertEqual(data.menuQuota(preferred: "week", at: now)?.window, "week")
        XCTAssertNil(data.menuQuota(preferred: "tokens", at: now))
        XCTAssertEqual(data.active(at: now).count, 4)
    }

    func testMixedWeekKeepsHistoryAndFiltersItsIntervals() throws {
        let start = 1_700_000_000
        let samples: [[String: Any]] = ["plus", "prolite"].enumerated().map { i, plan in
            ["plan": plan, "start_at": start + i * 15, "end_at": start + i * 15 + 10,
             "stamp": start + i * 15 + 5, "points": i + 1, "model": "gpt-6.3-astra",
             "by_mode": ["Fast": ["input": 50, "tokens": 100, "read": 0, "cache_input": 50]]]
        }
        let mixed = try cycle("prolite", changes: ["plans": ["plus", "prolite"], "efficiency": samples])
        XCTAssertNil(mixed.tokensPerPoint())
        let data = report([mixed])
        XCTAssertEqual(WeeklyQuota(data).sections.map(\.unit), [.plus, .native("prolite")])
        for (plan, points) in [("Plus", 1.0), ("Pro", 2.0)] {
            let page = WeeklyQuota(data, plan: plan)
            XCTAssertEqual(page.history.map(\.id), [mixed.id])
            XCTAssertEqual(page.sections.count, 1)
            XCTAssertEqual(page.sections.first?.samples.map(\.points), [points])
        }
        for changes: [String: Any] in [["overlap": true], ["conflict": true], ["account_verified": false],
                                       ["partial": true], ["unverified_tokens": 1]] {
            let unavailable = try cycle("plus", legacy: true, changes: changes)
            XCTAssertNil(unavailable.tokensPerPoint())
            let page = WeeklyQuota(report([unavailable]))
            XCTAssertEqual(page.history.count, 1)
            XCTAssertTrue(page.sections.isEmpty)
        }
        XCTAssertNil(try cycle("plus", used: 0).tokensPerPoint())
    }
}
