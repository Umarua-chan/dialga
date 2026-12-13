import SwiftUI
import XCTest
@testable import Dialga

final class LanguageTests: XCTestCase {
    func testWeightSourcesAndOfficialDestination() {
        XCTAssertEqual(QuotaWeights.pricingURL.absoluteString,
                       "https://learn.chatgpt.com/docs/pricing?codex-pricing-plans=individual#token-rates")
        let keys = ["模型权重", "默认权重来源", "官方比例", "Dialga 默认", "自定义", "查看 OpenAI 官方 Token 费率"]
        XCTAssertEqual(keys.map { AppLanguage.chinese.text($0) }, keys)
        XCTAssertEqual(keys.map { AppLanguage.english.text($0) },
                       ["Model weights", "Source of default weights", "Official ratio", "Dialga default", "Custom", "View OpenAI token rates"])
    }

    func testModelWeightDisclosureAndFormula() {
        let keys = ["高级", "展开或收起高级设置", "已展开", "已折叠", "展开或收起模型权重", "计算方法与权重来源", "加权 Token 总量", "周额度消耗的百分点总和"]
        XCTAssertEqual(keys.map { AppLanguage.chinese.text($0) }, keys)
        XCTAssertEqual(keys.map { AppLanguage.english.text($0) }, [
            "Advanced", "Show or hide advanced settings", "Expanded", "Collapsed", "Show or hide model weights", "Calculation and weight sources",
            "Total weighted tokens", "Weekly quota used (percentage points)"
        ])
    }

    func testSwitchAndRelaunch() throws {
        let name = "com.umaru.dialga.tests." + UUID().uuidString
        let defaults = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        defaults.set("week", forKey: "menuMetric")
        defaults.set(17, forKey: "refreshSeconds")
        XCTAssertEqual(AppLanguage.saved(in: defaults), .chinese)
        let selection = AppStorage(wrappedValue: AppLanguage.chinese, "language", store: defaults)
        for language in [AppLanguage.english, .chinese] {
            selection.wrappedValue = language
            let reopened = try XCTUnwrap(UserDefaults(suiteName: name))
            XCTAssertEqual(AppLanguage.saved(in: reopened), language)
            XCTAssertEqual(reopened.string(forKey: "menuMetric"), "week")
            XCTAssertEqual(reopened.integer(forKey: "refreshSeconds"), 17)
        }
        defaults.set("invalid", forKey: "language")
        XCTAssertEqual(AppLanguage.saved(in: defaults), .chinese)
    }

    func testMenuTiersAndReadingNotes() {
        let en = AppLanguage.english
        XCTAssertEqual(ReportPage.allCases.map { en.text($0.rawValue) }, ["Usage", "Sessions", "Quota", "Settings"])
        XCTAssertEqual(en.known("模型"), "模型")
        XCTAssertEqual(en.tier("标准"), "Standard")
        XCTAssertEqual(en.known("unknown"), "Unknown")
        XCTAssertEqual(en.windowName("reserve_week"), "Reserve · Weekly")
        let evening = Calendar.current.date(bySettingHour: 20, minute: 0, second: 0, of: .now)!
        XCTAssertTrue(en.localTime(evening.timeIntervalSince1970).contains("20:00"))
        XCTAssertEqual(en.quotaDuration(3660), "1h 1m")
        XCTAssertEqual(en.text("读数时 Token %@", "42"), "Tokens at reading · 42")
        XCTAssertEqual(en.estimate("重置时间按官方剩余秒数估算。额度读数缺少账号标识"),
                       "Reset time estimated from the reported seconds remaining. Account ID missing from the quota reading")
        XCTAssertEqual(AppLanguage.chinese.text("用量"), "用量")
    }

    func testEnglishCoverageAndPlaceholders() throws {
        let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let sources = try FileManager.default.contentsOfDirectory(
            at: root.appendingPathComponent("Sources/Dialga"), includingPropertiesForKeys: nil)
        for file in sources.filter({ $0.pathExtension == "swift" }) + [root.appendingPathComponent("collector.py")] {
            let source = try String(contentsOf: file, encoding: .utf8)
            let literals = source.replacingOccurrences(of: "\"\"\"", with: "")
            for match in literals.matches(of: #/"([^"\n]*)"/#) {
                let key = String(match.1).replacingOccurrences(of: "\\n", with: "\n")
                guard key.unicodeScalars.contains(where: \.properties.isIdeographic), !["简体中文", "语言 / Language"].contains(key) else { continue }
                let value = AppLanguage.english.text(key)
                XCTAssertFalse(value.unicodeScalars.contains(where: \.properties.isIdeographic), "\(file.lastPathComponent) \(key)")
                XCTAssertEqual(value.components(separatedBy: "%@").count, key.components(separatedBy: "%@").count, key)
            }
        }
    }
}
