import Foundation

enum AppLanguage: String {
    case chinese = "zh-Hans"
    case english = "en"

    static func saved(in defaults: UserDefaults = .standard) -> Self {
        defaults.string(forKey: "language").flatMap(Self.init) ?? .chinese
    }

    var locale: Locale { Locale(identifier: self == .english ? "en_US@hours=h23" : "zh_CN") }

    private static let englishBundle: Bundle? = {
        #if DIALGA_APP
        let resources = Bundle.main
        #else
        let resources = Bundle.module
        #endif
        return resources.url(forResource: "en", withExtension: "lproj").flatMap(Bundle.init(url:))
    }()

    func text(_ key: String, _ values: String...) -> String {
        let format = self == .english ? Self.englishBundle?.localizedString(forKey: key, value: nil, table: nil) ?? key : key
        return values.isEmpty ? format : String(format: format, arguments: values)
    }

    func estimate(_ reason: String) -> String {
        reason.components(separatedBy: "。").map { text($0) }.joined(separator: self == .english ? ". " : "。")
    }

    func known(_ value: String) -> String {
        value.isEmpty || value.lowercased() == "unknown" ? text("未知") : value
    }

    func tier(_ value: String) -> String {
        value == "标准" || value == "未知" ? text(value) : value
    }

    func windowName(_ window: String) -> String {
        (window.hasPrefix("reserve_") ? "Reserve · " : "") + (window.hasSuffix("week") ? text("周额度") : text("5 小时"))
    }

    func localTime(_ epoch: TimeInterval) -> String {
        Date(timeIntervalSince1970: epoch).formatted(
            .dateTime.year().month(.twoDigits).day(.twoDigits).hour(.twoDigits(amPM: .omitted))
                .minute(.twoDigits).second(.twoDigits).locale(locale)
        )
    }

    func quotaDuration(_ seconds: Int) -> String {
        if seconds >= 86_400 {
            return text("%@ 天 %@ 小时", String(seconds / 86_400), String(seconds % 86_400 / 3600))
        }
        return text("%@ 小时 %@ 分钟", String(seconds / 3600), String(seconds % 3600 / 60))
    }
}
