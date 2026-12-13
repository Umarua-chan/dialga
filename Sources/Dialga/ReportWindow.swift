import AppKit
import Combine
import SwiftUI

enum ReportPage: String, CaseIterable {
    case usage = "用量", sessions = "会话", quota = "额度", settings = "设置"

    var symbol: String {
        switch self {
        case .usage: return "chart.bar"
        case .sessions: return "folder"
        case .quota: return "gauge.with.dots.needle.50percent"
        case .settings: return "gearshape"
        }
    }
}

@main
final class ReportWindow: NSObject, NSApplicationDelegate {
    static let shared = ReportWindow()
    private let store = ReportStore()
    private let popover = NSPopover()
    private var status: NSStatusItem!
    private var window: NSWindow?
    private var updates: AnyCancellable?
    private var refreshTimer: Timer?

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        importPreferences(into: .standard)
        app.delegate = shared
        app.run()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        let button = status.button
        button?.image = NSImage(systemSymbolName: ReportPage.quota.symbol, accessibilityDescription: "Dialga")
        button?.imagePosition = .imageLeading
        button?.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
        button?.target = self
        button?.action = #selector(toggle)
        button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        popover.behavior = .transient
        let panel = NSHostingController(rootView: InstrumentPopover(store: store))
        panel.sizingOptions = [.preferredContentSize]
        popover.contentViewController = panel
        updates = store.$report.receive(on: RunLoop.main).sink { [weak self] _ in self?.updateTitle() }
        NotificationCenter.default.addObserver(self, selector: #selector(preferencesChanged),
                                                name: UserDefaults.didChangeNotification, object: nil)
        preferencesChanged()
        Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in
            self?.updateTitle()
        }
        store.refresh()
    }

    @objc private func preferencesChanged() {
        updateTitle()
        let interval = TimeInterval(ReportStore.refreshSeconds)
        guard refreshTimer?.timeInterval != interval else { return }
        refreshTimer?.invalidate()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: interval, repeats: true) { [weak self] _ in
            self?.store.refresh()
        }
    }

    private func updateTitle() {
        let language = AppLanguage.saved()
        let name = "Dialga · " + language.text("Codex 用量监视器")
        window?.title = name
        status.button?.setAccessibilityLabel(name)
        let report = store.report
        let preferred = UserDefaults.standard.string(forKey: "menuMetric") ?? "5h"
        let today = Metrics(Period.today.rows(report?.activity ?? []))
        let value: String
        if let quota = report?.menuQuota(preferred: preferred, at: .now),
           let used = quota.used_percent {
            value = (quota.window.hasPrefix("reserve_") ? "R " : "") + (quota.window.hasSuffix("week") ? "Week " : "5h ") + percent(100 - used)
        } else {
            value = report == nil ? "Codex" : countText(today.tokens)
        }
        let title = " " + value
        if status.button?.title != title { status.button?.title = title }
        status.button?.toolTip = name + "  " + today.tokens.formatted() + language.text(" Token") +
            (report.map { "  ·  " + language.localTime($0.generated_at) } ?? "")
    }

    @objc private func toggle() {
        guard let button = status.button else { return }
        if NSApp.currentEvent?.type == .rightMouseUp {
            popover.performClose(nil)
            let language = AppLanguage.saved()
            let menu = NSMenu()
            for page in ReportPage.allCases {
                let item = menu.addItem(withTitle: language.text(page.rawValue), action: #selector(openPage(_:)), keyEquivalent: "")
                item.target = self
                item.representedObject = page
                item.image = NSImage(systemSymbolName: page.symbol, accessibilityDescription: nil)
            }
            menu.addItem(.separator())
            menu.addItem(withTitle: language.text("退出 Dialga"), action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
            menu.popUp(positioning: nil, at: NSPoint(x: 0, y: button.bounds.maxY), in: button)
        } else if popover.isShown {
            popover.performClose(nil)
        } else {
            store.refreshIfNeeded()
            if let view = popover.contentViewController?.view { popover.contentSize = view.fittingSize }
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
            popover.contentViewController?.view.window?.makeKey()
        }
    }

    @objc private func openPage(_ item: NSMenuItem) {
        if let page = item.representedObject as? ReportPage { present(page) }
    }

    func present(_ page: ReportPage) {
        popover.performClose(nil)
        store.page = page
        if window == nil {
            let controller = NSHostingController(rootView: ReportView(store: store))
            controller.sizingOptions = []
            let window = NSWindow(contentViewController: controller)
            window.title = "Dialga · " + AppLanguage.saved().text("Codex 用量监视器")
            window.styleMask = [.titled, .closable, .miniaturizable, .resizable]
            window.setContentSize(NSSize(width: 1000, height: 650))
            window.contentMinSize = NSSize(width: 840, height: 480)
            window.isReleasedWhenClosed = false
            window.setFrameAutosaveName("DialgaReport")
            if !window.setFrameUsingName("DialgaReport") { window.center() }
            self.window = window
        }
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
        store.refreshIfNeeded()
    }
}
