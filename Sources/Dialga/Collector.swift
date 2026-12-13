import Foundation
import SwiftUI

enum Collector {
    static let folder = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Dialga", isDirectory: true)

    static func cached() throws -> UsageReport {
        let data = try Data(contentsOf: folder.appendingPathComponent("snapshot.json"))
        return try JSONDecoder().decode(UsageReport.self, from: data)
    }

    static func collect() throws -> UsageReport {
        let process = Process()
        let python = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
            .first { FileManager.default.isExecutableFile(atPath: $0) }
        guard let python, let script = Bundle.main.path(forResource: "collector", ofType: "py") else {
            throw failure("找不到 Python 3 或包内采集器")
        }
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-I", "-B", script]
        process.environment = [
            "HOME": FileManager.default.homeDirectoryForCurrentUser.path,
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin"
        ]
        let errors = Pipe()
        process.standardError = errors
        process.standardOutput = FileHandle.nullDevice
        try process.run()
        let timeout = DispatchWorkItem { if process.isRunning { process.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + 600, execute: timeout)
        defer { timeout.cancel() }
        let data = errors.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            let message = String(decoding: data, as: UTF8.self)
            if message.contains("Dialga import failed") { throw failure("导入失败，请检查历史数据格式与读取权限后刷新") }
            if message.contains("zstd") { throw failure("压缩日志读取失败，请检查 zstd 或 Python 3.14") }
            if message.contains("PermissionError") { throw failure("无权读取 Codex 记录或写入快照") }
            throw failure(process.terminationReason == .uncaughtSignal ? "采集超时或中断" : "无法读取 Codex 记录，请检查日志与磁盘空间")
        }
        return try cached()
    }

    private static func failure(_ description: String) -> NSError {
        NSError(domain: "Collector", code: 1, userInfo: [NSLocalizedDescriptionKey: description])
    }
}

final class ReportStore: ObservableObject {
    @Published var page = ReportPage.usage {
        didSet { if page != .settings { reportPage = page } }
    }
    private(set) var reportPage = ReportPage.usage
    @Published private(set) var report: UsageReport?
    @Published private(set) var weights: [String: QuotaWeights] {
        didSet { QuotaWeights.save(weights, in: defaults) }
    }
    private let defaults: UserDefaults
    @Published private(set) var loading = false
    @Published private(set) var error: String?

    init(report: UsageReport? = try? Collector.cached(), defaults: UserDefaults = .standard) {
        self.defaults = defaults
        weights = QuotaWeights.saved(in: defaults)
        if let report { accept(report) }
    }

    func accept(_ report: UsageReport) {
        var models = Set(report.activity.map(\.model))
        for cycle in report.quota_history {
            models.formUnion(cycle.models.map(\.model))
            models.formUnion(cycle.window_models.map(\.model))
            models.formUnion(cycle.efficiency?.map(\.model) ?? [])
        }
        let new = Set(models.compactMap(QuotaWeights.modelID)).subtracting(weights.keys)
        if !new.isEmpty {
            var table = weights
            for id in new { table[id] = .fallback }
            weights = table
        }
        self.report = report
    }

    func saveWeight(_ text: String, for model: String, field: WritableKeyPath<QuotaWeights, Double>) {
        guard let value = QuotaWeights.parse(text), var row = weights[model], row[keyPath: field] != value else { return }
        row[keyPath: field] = value
        weights[model] = row
    }

    static var refreshSeconds: Int {
        let seconds = UserDefaults.standard.integer(forKey: "refreshSeconds")
        return seconds > 0 ? seconds : 60
    }

    func refreshIfNeeded() {
        if Date().timeIntervalSince1970 - (report?.generated_at ?? 0) >= Double(Self.refreshSeconds) {
            refresh()
        }
    }

    func refresh() {
        guard !loading else { return }
        loading = true
        error = nil
        DispatchQueue.global(qos: .utility).async {
            let result = Result { try Collector.collect() }
            DispatchQueue.main.async {
                switch result {
                case .success(let report): self.accept(report)
                case .failure(let error): self.error = (error as NSError).domain == "Collector"
                    ? error.localizedDescription : "无法读取 Codex 记录，请检查日志与磁盘空间"
                }
                self.loading = false
            }
        }
    }
}
