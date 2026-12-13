import CoreText
import SwiftUI

struct InstrumentPalette {
    let dark: Bool

    var surface: Color { color(light: 0xf9f8f4, dark: 0x222620) }
    var ink: Color { color(light: 0x282e26, dark: 0xeef0e8) }
    var muted: Color { color(light: 0x51594d, dark: 0xb4beb0) }
    var rule: Color { color(light: 0xdde0d6, dark: 0x454e42) }
    var tick: Color { color(light: 0x899382, dark: 0x839280) }
    var accent: Color { color(light: 0x4c7358, dark: 0x8ec09b) }
    var low: Color { color(light: 0x995733, dark: 0xe5a37e) }

    private func color(light: UInt32, dark darkValue: UInt32) -> Color {
        let value = dark ? darkValue : light
        return Color(.sRGB, red: Double((value >> 16) & 255) / 255,
                     green: Double((value >> 8) & 255) / 255,
                     blue: Double(value & 255) / 255)
    }
}

enum InstrumentType {
    private static let registered: Bool = {
        guard let font = Bundle.main.url(forResource: "SpaceGrotesk-Regular", withExtension: "ttf",
                                         subdirectory: "Fonts") else { return false }
        return CTFontManagerRegisterFontsForURL(font as CFURL, .process, nil)
    }()

    static func face(_ size: CGFloat) -> Font {
        registered ? .custom("SpaceGrotesk-Regular", size: size, relativeTo: .body) : .system(size: size)
    }
}

struct InstrumentRule: View {
    let palette: InstrumentPalette

    var body: some View {
        Rectangle().fill(palette.rule).frame(height: 1).accessibilityHidden(true)
    }
}

struct InstrumentActionStyle: ButtonStyle {
    let palette: InstrumentPalette
    @Environment(\.isEnabled) private var enabled
    @Environment(\.isFocused) private var focused
    @State private var hovered = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .background {
                RoundedRectangle(cornerRadius: 5)
                    .fill(palette.ink.opacity(configuration.isPressed ? 0.11 : hovered && enabled ? 0.06 : 0))
            }
            .overlay {
                if focused {
                    RoundedRectangle(cornerRadius: 5).strokeBorder(palette.accent, lineWidth: 1)
                }
            }
            .contentShape(Rectangle())
            .opacity(enabled ? 1 : 0.45)
            .onHover { hovered = $0 }
    }
}


struct RefreshButton: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    @ObservedObject var store: ReportStore

    var body: some View {
        Button(action: store.refresh) {
            if store.loading { ProgressView().controlSize(.small) }
            else { Image(systemName: "arrow.clockwise") }
        }
        .frame(width: 24, height: 22)
        .disabled(store.loading)
        .accessibilityLabel(language.text("刷新"))
        .help(language.text("刷新"))
    }
}

struct InstrumentPopover: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    @ObservedObject var store: ReportStore
    @Environment(\.colorScheme) private var scheme
    @State private var recent = false

    private var palette: InstrumentPalette { InstrumentPalette(dark: scheme == .dark) }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 9) {
                Text("Dialga").font(InstrumentType.face(18))
                Text(language.text("Codex 用量监视器")).foregroundStyle(palette.muted)
                Spacer()
                RefreshButton(store: store)
                action(.settings)
            }
            if let error = store.error { Text(language.text("刷新失败 · ") + language.text(error)).foregroundStyle(palette.low) }
            if let report = store.report {
                TimelineView(.periodic(from: .now, by: 15)) { clock in
                    content(report, now: clock.date)
                }
            } else if store.loading {
                Text(language.text("正在读取 Codex 会话和额度…")).foregroundStyle(palette.muted)
            }
            InstrumentRule(palette: palette)
            HStack(spacing: 14) {
                ForEach([ReportPage.usage, .sessions, .quota], id: \.self) { action($0) }
                Spacer()
                if let stamp = store.report?.generated_at {
                    HStack(spacing: 2) {
                        if language == .english { Text("Updated") }
                        Text(Date(timeIntervalSince1970: stamp), style: .relative)
                        Text(language.text("前刷新"))
                    }.help(language.text("本机快照 · ") + language.localTime(stamp))
                }
            }
            .foregroundStyle(palette.accent)
            .font(InstrumentType.face(12))
        }
        .buttonStyle(InstrumentActionStyle(palette: palette))
        .font(InstrumentType.face(14))
        .foregroundStyle(palette.ink)
        .padding(.horizontal, 26).padding(.vertical, 16)
        .frame(width: language == .english ? 540 : 480)
        .environment(\.locale, language.locale)
        .background(palette.surface)
        .fixedSize()
    }

    private func action(_ page: ReportPage) -> some View {
        Button { ReportWindow.shared.present(page) } label: {
            Label(language.text(page.rawValue), systemImage: page.symbol)
                .labelStyle(.titleAndIcon)
                .padding(.vertical, 3)
        }.help(language.text(page.rawValue))
    }

    private func content(_ report: UsageReport, now: Date) -> some View {
        let windows = report.active(at: now)
        let today = Period.today.rows(report.activity, now: now)
        let last = report.activity.map(\.date).max()
        let showRecent = today.isEmpty && recent && last != nil
        let rows = showRecent ? Period.day.rows(report.activity, day: last ?? now) : today
        let metrics = Metrics(rows)
        return VStack(alignment: .leading, spacing: 12) {
            if let warning = report.warning { Text(language.text(warning)).foregroundStyle(palette.low) }
            if windows.isEmpty && report.warning == nil {
                let expired = report.quota.contains { ($0.resets_at ?? .infinity) <= now.timeIntervalSince1970 }
                Text(expired ? language.text("额度读数已过期，等待新读数") : language.text("本机 Codex 日志和已保存的记录中暂无额度读数"))
                    .foregroundStyle(palette.muted)
            } else {
                ForEach(windows, id: \.window) { quota in
                    if let used = quota.used_percent, let reset = quota.resets_at, let stamp = quota.observed_at {
                        VStack(alignment: .leading, spacing: 3) {
                            HStack {
                                Text([quotaPlan(quota.plan), language.windowName(quota.window), language.text("剩余")].compactMap { $0 }.joined(separator: " · "))
                                Spacer()
                                Text(language.text("距重置"))
                            }
                            .font(InstrumentType.face(12)).foregroundStyle(palette.muted)
                            HStack(spacing: 16) {
                                Text(percent(100 - used)).font(InstrumentType.face(30))
                                scale(fraction: (100 - used) / 100)
                                Text(Date(timeIntervalSince1970: reset), style: .relative)
                                    .font(InstrumentType.face(16)).fixedSize()
                            }
                            .help(language.text("已用 %@ · 读数 %@ · 重置 %@", percent(used), language.localTime(stamp), language.localTime(reset)))
                        }
                        .accessibilityElement(children: .combine)
                    }
                }
                if let stamp = windows.compactMap(\.observed_at).min() {
                    Text(language.text("额度读数  ") + language.localTime(stamp)).font(InstrumentType.face(11)).foregroundStyle(palette.muted)
                }
            }
            InstrumentRule(palette: palette)
            HStack(alignment: .firstTextBaseline) {
                Text(showRecent ? (last ?? now).formatted(.dateTime.year().month().day().locale(language.locale)) : language.text("今日"))
                Text(countText(metrics.tokens) + language.text(" Token")).font(InstrumentType.face(18))
                    .help(metrics.tokens.formatted() + language.text(" Token"))
                    .accessibilityLabel(metrics.tokens.formatted() + language.text(" Token"))
                Spacer()
                if today.isEmpty, last != nil {
                    Button(showRecent ? language.text("返回今日") : language.text("查看最近记录")) { recent.toggle() }.foregroundStyle(palette.accent)
                }
            }
            if !rows.isEmpty {
                breakdown(rows, total: metrics)
            } else if last == nil {
                Text(language.text("未找到本机 Codex 用量")).foregroundStyle(palette.muted)
            }
        }
    }

    @ViewBuilder
    private func breakdown(_ rows: [Activity], total: Metrics) -> some View {
        let groups = UsageGroup.breakdown(rows, language: language)
        let multiple = groups.count > 1
        if multiple { statistics(total) }
        let table = Grid(horizontalSpacing: 12, verticalSpacing: 6) {
            GridRow {
                Text(groups.count > 4 ? language.text("模型 · %@ 组", groups.count.formatted()) : language.text("模型"))
                    .frame(minWidth: 125, maxWidth: .infinity, alignment: .leading)
                    .gridColumnAlignment(.leading)
                Text(language.text("强度")).frame(maxWidth: .infinity)
                Text(language.text("速度档位")).frame(maxWidth: .infinity).help(language.text("Codex 本机请求设置"))
                if multiple { Text(language.text("Token")).gridColumnAlignment(.trailing) }
            }
            .font(InstrumentType.face(12)).foregroundStyle(palette.muted)
            ForEach(groups, id: \.key) { group, value in
                GridRow {
                    Text(group.model).truncationMode(.middle).help(group.model)
                    Text(group.effort)
                    Text(group.requested)
                    if multiple { Text(value.tokens.formatted()).fixedSize() }
                }
                .lineLimit(1)
                .accessibilityElement(children: .combine)
                .accessibilityLabel(language.text("%@，强度 %@，速度档位 %@，%@ Token", group.model, group.effort, group.requested, value.tokens.formatted()))
                statistics(value).gridCellUnsizedAxes(.horizontal)
                if group != groups.last?.key {
                    InstrumentRule(palette: palette).gridCellUnsizedAxes(.horizontal)
                }
            }
        }
        if groups.count > 4 {
            ScrollView { table }.frame(height: 228)
        } else {
            table
        }
    }

    private func statistics(_ metrics: Metrics) -> some View {
        HStack(spacing: 6) {
            Text(language.text("缓存读 ") + (metrics.cacheSamples > 0 ? countText(metrics.read) : "—"))
                .help(metrics.cacheHelp(language))
                .frame(maxWidth: .infinity, alignment: .leading)
            Text(language.text("命中 ") + metrics.hit).help(metrics.cacheHelp(language))
                .frame(maxWidth: .infinity)
            Text("TTFT " + metrics.ttftDisplay).help(metrics.ttftHelp(language))
                .frame(maxWidth: .infinity)
            Group {
                if metrics.generation.rate == nil, metrics.elapsed.rate != nil {
                    Text(language.text("含等待 ") + metrics.elapsed.display + " t/s").help(metrics.elapsedHelp(language))
                } else {
                    Text(metrics.generation.rate == nil ? language.text("输出 —") : language.text("输出 ") + metrics.generation.display + " t/s")
                        .help(metrics.generationHelp(language))
                }
            }
            .frame(maxWidth: .infinity, alignment: .trailing)
        }
        .lineLimit(1).minimumScaleFactor(0.8)
        .font(InstrumentType.face(13)).foregroundStyle(palette.muted)
    }

    private func scale(fraction: Double) -> some View {
        VStack(spacing: 2) {
            Canvas { context, size in
                let width = size.width - 2
                var ticks = Path()
                ticks.move(to: CGPoint(x: 1, y: 11))
                ticks.addLine(to: CGPoint(x: 1 + width, y: 11))
                for index in 0...10 {
                    let x = 1 + width * CGFloat(index) / 10
                    ticks.move(to: CGPoint(x: x, y: 11))
                    ticks.addLine(to: CGPoint(x: x, y: index % 5 == 0 ? 3 : 7))
                }
                context.stroke(ticks, with: .color(palette.tick), lineWidth: 0.7)
                var level = Path()
                level.move(to: CGPoint(x: 1, y: 11))
                level.addLine(to: CGPoint(x: 1 + width * fraction, y: 11))
                level.addLine(to: CGPoint(x: 1 + width * fraction, y: 0))
                context.stroke(level, with: .color(fraction <= 0.1 ? palette.low : palette.accent), lineWidth: 1.8)
            }.frame(height: 13)
            ZStack {
                Text("50")
                HStack { Text("0"); Spacer(); Text("100%") }
            }.font(InstrumentType.face(11)).foregroundStyle(palette.muted)
        }.accessibilityHidden(true)
    }
}
