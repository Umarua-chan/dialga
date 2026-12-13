import XCTest
@testable import Dialga

final class ReportTests: XCTestCase {
    private func activity(_ fields: String, hour: TimeInterval = 0, model: String = "m",
                          effort: String = "high", requested: String = "priority",
                          actual: String = "default") throws -> Activity {
        let json = """
        {"hour":\(hour),"model":"\(model)","session":"s","project":"/p","effort":"\(effort)",
        "requested":"\(requested)","actual":"\(actual)",\(fields)}
        """
        return try JSONDecoder().decode(Activity.self, from: Data(json.utf8))
    }

    func testProjectTotalsPreserveWorkspacesAndOlderSnapshots() throws {
        let main = try activity(#""tokens":120"#)
        let linked = try activity(#""tokens":80,"workspace":"/w","cwd":"/w/subdir""#, model: "other")
        let projects = Dictionary(grouping: [main, linked], by: \.project)
        let rows = try XCTUnwrap(projects["/p"])
        let workspaces = Dictionary(grouping: rows, by: \.workspacePath)
        XCTAssertEqual(workspaces.mapValues { Metrics($0).tokens }, ["/p": 120, "/w": 80])
        XCTAssertEqual(Metrics(rows).tokens, 200)
    }

    func testModelDistributionMatchesSummary() throws {
        let rows = try [
            activity(#""tokens":20,"read":15"#, model: "b"),
            activity(#""tokens":40,"workspace":"/w""#, model: "b", effort: "low", requested: "standard"),
            activity(#""tokens":20"#, model: "a"),
            activity(#""tokens":15,"retained":true"#, model: "unknown"),
            activity(#""tokens":5"#, model: "")
        ]
        let models = ModelUsage.distribution(rows)
        XCTAssertEqual(models.map(\.model), ["b", "a", "未知"])
        XCTAssertEqual(models.map(\.tokens), [60, 20, 20])
        XCTAssertEqual(models.reduce(0) { $0 + $1.tokens }, Metrics(rows).tokens)
        XCTAssertEqual(ModelUsage.distribution([rows[0]]).map(\.tokens), [20])
        XCTAssertTrue(ModelUsage.distribution([try activity(#""tokens":0"#)]).isEmpty)
    }

    func testMenuBreakdown() throws {
        let rows = try [
            activity(#""tokens":30,"read":10,"cache_input":20,"perf":{"generation":{"o":10,"g":1,"n":1}}"#),
            activity(#""tokens":100,"read":70,"cache_input":80,"perf":{"generation":{"o":20,"g":4,"n":1}}"#,
                     hour: 3600, requested: "fast", actual: "standard"),
            activity(#""tokens":40"#, model: "other"),
            activity(#""tokens":20"#, effort: "low"),
            activity(#""tokens":10"#, requested: "default"),
            activity(#""tokens":50"#, actual: "unknown"),
            activity(#""tokens":5"#, model: "", effort: "unknown", requested: "auto", actual: "")
        ]
        let groups = UsageGroup.breakdown(rows)
        XCTAssertEqual(groups.map(\.value.tokens), [180, 40, 20, 10, 5])
        XCTAssertEqual(groups.reduce(0) { $0 + $1.value.tokens }, Metrics(rows).tokens)
        XCTAssertEqual(groups[0].value.generation.rate, 6)
        XCTAssertEqual(groups[0].value.read, 80)
        XCTAssertEqual(groups[0].value.cacheInput, 100)
        XCTAssertEqual(groups[0].key, UsageGroup(model: "m", effort: "high", requested: "Fast"))
        XCTAssertEqual(groups.last?.key, UsageGroup(model: "未知", effort: "未知", requested: "未知"))
    }

    func testTurnLatencyMedianAcrossRows() throws {
        let first = try activity(#""tokens":10,"ttft_ms":[100, 900, 5000]"#)
        let second = try activity(#""tokens":20,"ttft_ms":[1100, -1]"#, actual: "unknown")
        let third = try activity(#""tokens":15,"ttft_ms":[3000]"#, requested: "default")
        let groups = UsageGroup.breakdown([third, second, first])
        XCTAssertEqual(groups[0].value.ttft, 1)
        XCTAssertEqual(groups[0].value.ttftCount, 4)
        XCTAssertEqual(groups[1].value.ttft, 3)
        XCTAssertEqual(Metrics([first, second, third]).ttft, 1.1)
        XCTAssertEqual(Metrics([first]).ttftDisplay, "900 ms")
        XCTAssertNil(Metrics([second]).generation.rate)
    }

    func testParetoFrontierUsesRawRatesAndPreservesTies() throws {
        func point(_ name: String, _ rate: Int, _ ms: Int) throws -> ParetoPoint {
            let row = try activity("""
            "tokens":5000,"ttft_ms":[\(ms)],"perf":{"generation":{"o":\(rate),"g":100,"n":1}}
            """)
            return try XCTUnwrap(ParetoPoint(name: name, model: "m", metrics: Metrics([row]), speed: .generation))
        }
        let points = try [point("fast", 4000, 2000), point("equal", 4000, 2000),
                          point("slower", 3999, 2000), point("later", 4000, 2001),
                          point("quick", 2000, 500), point("dominated", 1500, 3000)]
        XCTAssertEqual(ParetoPoint.frontier(points).map(\.id), ["fast", "equal", "quick"])
        XCTAssertEqual(ParetoPoint.frontier([points[2]]).map(\.id), ["slower"])
        XCTAssertTrue(ParetoPoint.frontier([]).isEmpty)
    }

    func testParetoSpeedSwitchAndMissingSamples() throws {
        let first = try activity("""
        "tokens":300,"ttft_ms":[0,1000,2000],
        "perf":{"generation":{"o":100,"g":1,"n":1},"elapsed":{"o":100,"g":10,"n":1}}
        """)
        let second = try activity("""
        "tokens":100,"ttft_ms":[1500],"perf":{"elapsed":{"o":80,"g":2,"n":1}}
        """)
        let missing = try activity(#""tokens":200,"perf":{"generation":{"o":200,"g":1,"n":1}}"#)
        func points(_ speed: UsageMetric) -> [ParetoPoint] {
            [first, second, missing].enumerated().compactMap { i, row in
                ParetoPoint(name: String(i), model: row.model, metrics: Metrics([row]), speed: speed)
            }
        }
        XCTAssertEqual(points(.generation).map(\.rate), [100])
        XCTAssertEqual(points(.elapsed).map(\.rate), [10, 40])
        XCTAssertEqual(points(.elapsed).map(\.delay), [1, 1.5])
        XCTAssertEqual(ParetoPoint.frontier(points(.elapsed)).count, 2)
    }

    func testWeightedSamples() throws {
        let first = try activity("""
        "tokens":200,"input":100,"output":100,"requests":1,"cache_input":100,"read":50,"cache_samples":1,
        "perf":{"generation":{"o":100,"g":1,"n":1}}
        """)
        let second = try activity("""
        "tokens":1100,"input":900,"output":200,"requests":2,"cache_input":900,"read":180,"cache_samples":2,
        "perf":{"generation":{"o":100,"g":4,"n":1},"elapsed":{"o":100,"g":10,"n":1}}
        """)
        let missing = try activity(#""tokens":700,"retained":true"#)
        let value = Metrics([first, second, missing])
        XCTAssertEqual(value.tokens, 2000)
        XCTAssertEqual(value.input + value.output + value.retained, value.tokens)
        XCTAssertEqual(value.generation.rate, 40)
        XCTAssertEqual(value.elapsed.rate, 10)
        XCTAssertEqual(value.cacheInput, 1000)
        XCTAssertEqual(value.read, 230)
        XCTAssertEqual(first.mode, "Fast")
        XCTAssertNil(value.ttft)
        XCTAssertEqual(value.ttftDisplay, "—")
        XCTAssertNil(Metrics([second]).ttft)
        XCTAssertNil(Metrics([missing]).generation.rate)
        XCTAssertEqual(Metrics([missing]).hit, "—")
    }

    func testMetricSortingUsesUnroundedValuesAndKeepsMissingLast() throws {
        let a = try activity("""
        "tokens":1000001,"input":999901,"output":100,"requests":1,"reasoning":20,"reasoning_samples":1,
        "read":100,"cache_input":1000,"cache_samples":1,"ttft_ms":[900],
        "perf":{"generation":{"o":100,"g":2,"n":1},"elapsed":{"o":100,"g":10,"n":1}}
        """)
        let b = try activity("""
        "tokens":1000002,"input":999952,"output":50,"requests":1,"reasoning":10,"reasoning_samples":1,
        "read":150,"cache_input":3000,"cache_samples":1,"ttft_ms":[1400],
        "perf":{"generation":{"o":50,"g":2,"n":1},"elapsed":{"o":50,"g":3,"n":1}}
        """)
        let groups = ["a": Metrics([a]), "b": Metrics([b]), "empty": Metrics([])]
        XCTAssertEqual(countText(a.tokens), countText(b.tokens))
        for column in UsageMetric.allCases {
            let firstA = [UsageMetric.output, .reasoning, .cache, .generation].contains(column)
            let order = firstA ? ["a", "b"] : ["b", "a"]
            XCTAssertEqual(column.sorted(groups, descending: true).map(\.key), order + ["empty"], column.rawValue)
            let ascending = column == .tokens ? ["empty", "a", "b"] : Array(order.reversed()) + ["empty"]
            XCTAssertEqual(column.sorted(groups, descending: false).map(\.key), ascending, column.rawValue)
        }
        XCTAssertEqual(countText(343_318_207), "343.3M")
        XCTAssertEqual(countText(26_229_655), "26.23M")
    }

    func testQuotaEfficiencyWeightsPointsAndGroupsLocalDays() throws {
        let start = Calendar.current.startOfDay(for: Date()).timeIntervalSince1970
        let json = """
        [{"stamp":\(start - 1),"model":"gpt-6.3-astra","points":3,"effort":"high","mode":"标准",
          "tokens":200,"input":200,"read":0,"cache_input":200},
         {"stamp":\(start),"model":"gpt-6.3-astra","points":7,"by_mode":{
          "标准":{"tokens":300,"input":300,"read":100,"cache_input":300},
          "Fast":{"tokens":100,"input":80,"read":20,"cache_input":80}}}]
        """
        let samples = try JSONDecoder().decode([QuotaSample].self, from: Data(json.utf8))
        let rows = QuotaEfficiency.breakdown(samples, weights: QuotaWeights.official)
        XCTAssertEqual(rows.map(\.model), ["gpt-6.3-astra"])
        let model = try XCTUnwrap(rows.first)
        XCTAssertEqual(model.total.rate, 60)
        XCTAssertEqual(model.total.weightedRate, 56.6)
        XCTAssertEqual(model.total.read, 120)
        XCTAssertEqual(model.total.cacheInput, 580)
        XCTAssertEqual(model.days.map(\.value.tokens), [200, 400])
        XCTAssertEqual(model.days.map(\.value.points), [3, 7])
        XCTAssertEqual(model.days.last?.value.weightedRate, 366.0 / 7)
    }

    func testQuotaReferenceRatesAndMissingData() throws {
        func rate(_ model: String, _ mode: String = "标准", covered: Int = 1000) -> Double? {
            let usage = QuotaUsage(tokens: 1100, input: 1000, read: 800, cache_input: covered)
            let sample = QuotaSample(stamp: 0, model: model, points: 2, byMode: [mode: usage])
            return QuotaEfficiency.breakdown([sample], weights: QuotaWeights.official).first?.total.weightedRate
        }
        for mode in ["标准", "Fast"] {
            for name in ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra"] {
                XCTAssertEqual(rate(name, mode), 370, name)
            }
            for name in ["gpt-6-astra", "gpt-6-sol", "gpt-6-luna"] {
                XCTAssertEqual(rate(name, mode), 390, name)
            }
            for name in ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"] {
                XCTAssertEqual(rate(name, mode), 440, name)
            }
        }
        XCTAssertNil(rate("gpt-6.3-astra", covered: 900))
        XCTAssertNil(rate("gpt-6.3-astra", "未知"))
        XCTAssertNil(rate("unknown"))
    }

    func testWeightedQuotaTrendUsesSameDenominatorAndSortsMissingLast() throws {
        let start = Calendar.current.startOfDay(for: Date()).timeIntervalSince1970
        func sample(_ model: String, _ points: Double, _ tokens: Int, _ input: Int, _ read: Int,
                    offset: Double = 0) -> QuotaSample {
            let usage = QuotaUsage(tokens: tokens, input: input, read: read, cache_input: input)
            return QuotaSample(stamp: start + offset, model: model, points: points, byMode: ["标准": usage])
        }
        let samples = [
            sample("gpt-6.3-astra", 2, 1100, 1000, 800),
            sample("gpt-6.3-astra", 3, 200, 200, 0, offset: -1),
            sample("gpt-6.2-sol", 1, 500, 500, 500),
            sample("unknown", 1, 900, 900, 0),
            sample("invalid", 0, 100, 100, 0)
        ]
        let groups = QuotaEfficiency.breakdown(samples, weights: QuotaWeights.official, weighted: true)
        XCTAssertEqual(groups.map(\.model), ["gpt-6.3-astra", "gpt-6.2-sol", "unknown"])
        XCTAssertEqual(QuotaEfficiency.breakdown(samples, weights: QuotaWeights.official).map(\.model), ["unknown", "gpt-6.2-sol", "gpt-6.3-astra"])
        let first = try XCTUnwrap(groups.first)
        XCTAssertEqual(first.total.weightedRate, 188)
        XCTAssertEqual(first.total.rate, 260)
        XCTAssertEqual(first.days.compactMap(\.value.weightedRate), [200.0 / 3, 370])
    }

    func testWeightEditsRecalculateRowsAndDaysWithoutChangingRawUsage() throws {
        let domain = "com.umaru.dialga.tests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: domain))
        defer { defaults.removePersistentDomain(forName: domain) }
        let rows = try ["new", "OPENAI/New", "unknown", "", "codex-auto-review"].map {
            try activity(#""tokens":20"#, model: $0)
        }
        let store = ReportStore(report: nil, defaults: defaults)
        store.accept(UsageReport(generated_at: 0, activity: rows, quota: [], quota_history: [], scan_errors: []))
        XCTAssertEqual(store.weights.count, QuotaWeights.official.count + 1)
        XCTAssertEqual(store.weights["new"], .fallback)
        XCTAssertEqual(store.report?.activity.map(\.model), rows.map(\.model))
        let name = "gpt-6.3-astra"
        let usage = QuotaUsage(tokens: 100, input: 80, read: 60, cache_input: 80)
        let samples = [
            QuotaSample(stamp: 0, model: name, points: 1, byMode: ["Fast": usage]),
            QuotaSample(stamp: 172800, model: name, points: 3, byMode: ["标准": usage]),
            QuotaSample(stamp: 0, model: "new", points: 2, byMode: ["标准": usage])
        ]
        let original = QuotaEfficiency.breakdown(samples, weights: store.weights, weighted: true)
        XCTAssertEqual(original.map(\.model), ["new", name])
        XCTAssertEqual(original[1].total.weightedRate, 61.5)
        XCTAssertEqual(store.weights[name]?.source(for: name), "官方比例")
        store.saveWeight(" 2.5 ", for: name, field: \.input)
        XCTAssertEqual(store.weights[name], QuotaWeights(input: 2.5, cached: 0.05, output: 5))
        store.saveWeight("0", for: name, field: \.cached)
        store.saveWeight("8", for: name, field: \.output)
        let updated = QuotaEfficiency.breakdown(samples, weights: store.weights, weighted: true)
        XCTAssertEqual(updated.map(\.model), [name, "new"])
        XCTAssertEqual(updated[0].total.weightedRate, 105)
        XCTAssertEqual(updated[0].days.compactMap(\.value.weightedRate), [210, 70])
        XCTAssertEqual(updated[0].total.weights, QuotaWeights(input: 2.5, cached: 0, output: 8))
        XCTAssertEqual(updated[0].total.hit, original[1].total.hit)
        XCTAssertEqual(updated[0].total.rate, original[1].total.rate)
        XCTAssertEqual(updated[0].total.points, original[1].total.points)
        XCTAssertEqual(updated[1].total.weightedRate, original[0].total.weightedRate)
        XCTAssertEqual(QuotaWeights.saved(in: defaults), store.weights)
    }

    func testZeroWeightsAndUnavailableWeightedResultsKeepTheOriginalDenominator() {
        let complete = QuotaUsage(tokens: 1100, input: 1000, read: 800, cache_input: 1000)
        let partial = QuotaUsage(tokens: 100, input: 50, read: 10, cache_input: 20)
        let first = QuotaSample(stamp: 0, model: "m", points: 2, byMode: ["标准": complete])
        let second = QuotaSample(stamp: 1, model: "m", points: 3, byMode: ["Fast": partial])
        let zero = QuotaWeights(input: 0, cached: 0, output: 0)
        XCTAssertEqual(QuotaTotals([first], weights: zero).weightedRate, 0)
        let combined = QuotaTotals([first, second], weights: zero)
        XCTAssertNil(combined.weightedRate)
        XCTAssertEqual(combined.rate, 240)
        XCTAssertEqual(combined.points, 5)
        let large = QuotaWeights(input: .greatestFiniteMagnitude, cached: 0, output: 0)
        XCTAssertNil(QuotaTotals([first], weights: large).weightedRate)
    }

    func testQuotaPlanDisplayAndMenuFallback() {
        let now = Date(timeIntervalSince1970: 10)
        func window(_ name: String, _ plan: String, _ stamp: Double) -> QuotaWindow {
            QuotaWindow(window: name, status: "observed", used_percent: 10, observed_at: stamp,
                        start_at: 0, resets_at: 100, tokens: nil, estimated: false,
                        estimate_reason: nil, source: "rollout", plan: plan)
        }
        func report(_ windows: [QuotaWindow]) -> UsageReport {
            UsageReport(generated_at: 10, activity: [], quota: windows, quota_history: [], scan_errors: [])
        }
        for plan in ["pro", "ProLite", "PRO-20x", "pro5x"] {
            XCTAssertEqual(quotaPlan(plan), "Pro")
        }
        XCTAssertEqual(quotaPlan("plus"), "Plus")
        XCTAssertEqual(quotaPlan("nonpro"), "Nonpro")
        let week = window("week", "prolite", 3)
        let cached = report([window("5h", "plus", 1), week, window("reserve_week", "plus", 4)])
        XCTAssertEqual(cached.active(at: now).map(\.window), ["week", "reserve_week"])
        XCTAssertEqual(cached.menuQuota(preferred: "5h", at: now)?.window, "week")
        let refreshed = report([week, window("5h", "PRO-5x", 4)])
        XCTAssertEqual(refreshed.menuQuota(preferred: "5h", at: now)?.window, "5h")
        XCTAssertEqual(refreshed.menuQuota(preferred: "week", at: now)?.window, "week")
        XCTAssertNil(refreshed.menuQuota(preferred: "tokens", at: now))
    }

    func testCalendarDaysAndResetBoundary() throws {
        let calendar = Calendar.current
        let start = calendar.startOfDay(for: Date.now)
        let first = try activity(#""tokens":8"#, hour: start.timeIntervalSince1970)
        let prior = try activity(#""tokens":9"#, hour: start.timeIntervalSince1970 - 1)
        XCTAssertEqual(Period.today.rows([prior, first], now: start).map(\.tokens), [8])
        XCTAssertEqual(Period.day.rows([prior, first], day: prior.date).map(\.tokens), [9])
        XCTAssertEqual(Period.week.rows([prior, first], now: start).count, 2)
        let quota = QuotaWindow(window: "week", status: "observed", used_percent: 0,
            observed_at: 1, start_at: 0, resets_at: 3, tokens: 0, estimated: false,
            estimate_reason: nil, source: "api", plan: "plus")
        XCTAssertFalse(quota.active(at: Date(timeIntervalSince1970: 0)))
        XCTAssertTrue(quota.active(at: Date(timeIntervalSince1970: 2)))
        XCTAssertFalse(quota.active(at: Date(timeIntervalSince1970: 3)))
    }
}
