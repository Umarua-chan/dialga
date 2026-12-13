import Foundation

struct QuotaWeights: Equatable {
    var input, cached, output: Double

    static let pricingURL = URL(string: "https://learn.chatgpt.com/docs/pricing?codex-pricing-plans=individual#token-rates")!
    static let fallback = Self(input: 1, cached: 0.1, output: 5)

    // Standard rates divided by each model's own uncached input rate.
    static let official: [String: Self] = [
        "gpt-6.3-astra": Self(input: 1, cached: 0.05, output: 5),
        "gpt-6.2-astra": Self(input: 1, cached: 0.05, output: 5),
        "gpt-6.2-sol": Self(input: 1, cached: 0.05, output: 5),
        "gpt-6.1-sol": Self(input: 1, cached: 0.05, output: 5),
        "gpt-6.1-terra": Self(input: 1, cached: 0.05, output: 5),
        "gpt-6-astra": Self(input: 1, cached: 0.1, output: 5),
        "gpt-6-sol": Self(input: 1, cached: 0.1, output: 5),
        "gpt-6-luna": Self(input: 1, cached: 0.1, output: 5),
        "gpt-5.6-sol": Self(input: 1, cached: 0.1, output: 6),
        "gpt-5.6-terra": Self(input: 1, cached: 0.1, output: 6),
        "gpt-5.6-luna": Self(input: 1, cached: 0.1, output: 6)
    ]

    private static let autoReview = "codex-auto-review"

    private static func normalizedID(_ raw: String) -> String {
        var id = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if id.hasPrefix("openai/") { id.removeFirst("openai/".count) }
        return id
    }

    static func isAutoReview(_ raw: String) -> Bool {
        normalizedID(raw) == autoReview
    }

    static func modelID(_ raw: String) -> String? {
        let id = normalizedID(raw)
        return id.isEmpty || id == "unknown" || id == "<synthetic>" || id == autoReview ? nil : id
    }

    static func parse(_ text: String) -> Double? {
        guard let value = Double(text.trimmingCharacters(in: .whitespacesAndNewlines)),
              value.isFinite, value >= 0 else { return nil }
        return value
    }

    static func text(_ value: Double) -> String {
        let text = String(value)
        return text.hasSuffix(".0") ? String(text.dropLast(2)) : text
    }

    func source(for model: String) -> String {
        let official = Self.official[model]
        if self != (official ?? Self.fallback) { return "自定义" }
        return official == nil ? "Dialga 默认" : "官方比例"
    }

    static func saved(in defaults: UserDefaults) -> [String: Self] {
        var table = official
        let stored = defaults.dictionary(forKey: "modelWeights") ?? [:]
        let kept = stored.filter { !isAutoReview($0.key) }
        if kept.count != stored.count { defaults.set(kept, forKey: "modelWeights") }
        for (name, raw) in kept {
            guard let id = modelID(name), let values = raw as? [String: NSNumber],
                  let input = values["input"], let cached = values["cached"], let output = values["output"],
                  [input, cached, output].allSatisfy({
                      CFGetTypeID($0) != CFBooleanGetTypeID() && $0.doubleValue.isFinite && $0.doubleValue >= 0
                  }) else { continue }
            table[id] = Self(input: input.doubleValue, cached: cached.doubleValue, output: output.doubleValue)
        }
        return table
    }

    static func save(_ table: [String: Self], in defaults: UserDefaults) {
        let saved = table.filter { !isAutoReview($0.key) && official[$0.key] != $0.value }
        defaults.set(saved.mapValues { ["input": $0.input, "cached": $0.cached, "output": $0.output] },
                     forKey: "modelWeights")
    }
}
