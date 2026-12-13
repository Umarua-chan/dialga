import Foundation

func importPreferences(into defaults: UserDefaults, sourceDomain: String = "local.tokei.fork") {
    guard !defaults.bool(forKey: "preferencesImported") else { return }
    let source = defaults.persistentDomain(forName: sourceDomain) ?? [:]
    if defaults.object(forKey: "menuMetric") == nil,
       let metric = source["menuMetric"] as? String, ["5h", "week", "tokens"].contains(metric) {
        defaults.set(metric, forKey: "menuMetric")
    }
    if defaults.object(forKey: "refreshSeconds") == nil,
       let number = source["refreshSeconds"] as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
       let seconds = number as? Int, seconds > 0 {
        defaults.set(seconds, forKey: "refreshSeconds")
    }
    defaults.set(true, forKey: "preferencesImported")
}
