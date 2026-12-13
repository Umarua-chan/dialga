import XCTest
@testable import Dialga

final class PreferencesTests: XCTestCase {
    func testInvalidWeightsNeverOverwriteAValidEditOrAnotherPreference() throws {
        let name = "com.umaru.dialga.tests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        defaults.set("week", forKey: "menuMetric")
        defaults.set(["a": "plus"], forKey: "weeklyPlans")
        let model = "gpt-6.1-terra"
        let mixed: [String: Any] = [
            model: ["input": -1, "cached": 1, "output": 1],
            "invalid": ["input": true, "cached": 2, "output": 3] as [String: Any],
            "incomplete": ["input": 1],
            "other": ["input": 0.5, "cached": 0.25, "output": 0.0]
        ]
        defaults.set(mixed, forKey: "modelWeights")
        let store = ReportStore(report: nil, defaults: defaults)
        XCTAssertEqual(store.weights[model], QuotaWeights.official[model])
        XCTAssertEqual(store.weights.count, QuotaWeights.official.count + 1)
        XCTAssertEqual(store.weights["other"], QuotaWeights(input: 0.5, cached: 0.25, output: 0))
        store.saveWeight("0.0000000125", for: model, field: \.cached)
        let valid = store.weights
        for invalid in ["", " ", "-0.1", "nan", "Infinity", "-inf", "1e999", "1.2.3", "1x", "1,2"] {
            store.saveWeight(invalid, for: model, field: \.cached)
            XCTAssertEqual(store.weights, valid, invalid)
        }
        let reopened = try XCTUnwrap(UserDefaults(suiteName: name))
        XCTAssertEqual(QuotaWeights.saved(in: reopened), valid)
        XCTAssertEqual(WeeklyPlan.saved(in: reopened), ["a": .plus])
        XCTAssertEqual(reopened.string(forKey: "menuMetric"), "week")
        let value = try XCTUnwrap(valid[model]?.cached)
        XCTAssertEqual(QuotaWeights.parse(QuotaWeights.text(value)), 0.0000000125)
    }

    func testImportIsReadOnlyAndOnlyFillsMissingSettingsOnce() throws {
        let source = "com.umaru.dialga.tests." + UUID().uuidString
        let name = source + ".destination"
        let target = try XCTUnwrap(UserDefaults(suiteName: name))
        defer {
            target.removePersistentDomain(forName: source)
            target.removePersistentDomain(forName: name)
        }
        target.setPersistentDomain(["menuMetric": "week", "refreshSeconds": 12, "auth": "fixture"],
                                   forName: source)
        target.set("tokens", forKey: "menuMetric")
        importPreferences(into: target, sourceDomain: source)
        XCTAssertEqual(target.string(forKey: "menuMetric"), "tokens")
        XCTAssertEqual(target.integer(forKey: "refreshSeconds"), 12)
        XCTAssertNil(target.object(forKey: "auth"))
        target.removeObject(forKey: "refreshSeconds")
        importPreferences(into: target, sourceDomain: source)
        XCTAssertNil(target.object(forKey: "refreshSeconds"))
        XCTAssertEqual(target.persistentDomain(forName: source)?["refreshSeconds"] as? Int, 12)
        target.removePersistentDomain(forName: name)
        target.setPersistentDomain(["menuMetric": "other", "refreshSeconds": true], forName: source)
        importPreferences(into: target, sourceDomain: source)
        XCTAssertNil(target.object(forKey: "menuMetric"))
        XCTAssertNil(target.object(forKey: "refreshSeconds"))
    }
}
