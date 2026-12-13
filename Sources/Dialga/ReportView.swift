import SwiftUI
import Charts

struct ReportView: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    @ObservedObject var store: ReportStore
    @Environment(\.colorScheme) private var scheme
    @State private var period = Period.month
    @State private var day = Date.now

    var body: some View {
        let palette = InstrumentPalette(dark: scheme == .dark)
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Picker(language.text("查看"), selection: $store.page) {
                    ForEach(ReportPage.allCases, id: \.self) { page in
                        Text(language.text(page.rawValue)).tag(page)
                    }
                }
                .pickerStyle(.segmented).labelsHidden().fixedSize()
                Spacer()
                if store.page == .usage || store.page == .sessions {
                    if period == .day {
                        DatePicker(language.text("日期"), selection: $day, in: ...Date.now, displayedComponents: .date)
                            .labelsHidden().fixedSize()
                    }
                    Picker(language.text("范围"), selection: $period) {
                        ForEach(Period.allCases, id: \.self) { Text(language.text($0.rawValue)).tag($0) }
                    }.labelsHidden().fixedSize()
                }
                RefreshButton(store: store).buttonStyle(InstrumentActionStyle(palette: palette))
            }
            .padding(.horizontal, 20).padding(.vertical, 13)
            InstrumentRule(palette: palette)
            // Keep the settings overlay mounted when the first snapshot replaces the placeholder.
            ZStack {
                if let report = store.report {
                    switch store.reportPage {
                    case .usage, .sessions:
                        let rows = period.rows(report.activity, day: day)
                        if rows.isEmpty {
                            VStack(spacing: 12) {
                                Text(language.text("所选日期没有本机用量"))
                                if let last = report.activity.map(\.date).max() {
                                    Button(language.text("查看最近记录")) { day = last; period = .day }
                                }
                            }
                        } else if store.reportPage == .sessions {
                            SessionsView(rows: rows)
                        } else {
                            UsageView(rows: rows, hourly: period == .today || period == .day)
                        }
                    case .quota: QuotaMonitorView(report: report, weights: store.weights)
                    case .settings: EmptyView()
                    }
                } else {
                    Text(store.loading ? language.text("正在读取 Codex 会话和额度…") : language.text("没有可用快照"))
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .opacity(store.page == .settings ? 0 : 1)
            .disabled(store.page == .settings)
            .accessibilityHidden(store.page == .settings)
            .overlay { if store.page == .settings { SettingsView(store: store) } }
            InstrumentRule(palette: palette)
            HStack {
                if let error = store.error {
                    Text(language.text("刷新失败 · ") + language.text(error)).foregroundStyle(palette.low).textSelection(.enabled)
                } else if store.loading {
                    Text(language.text("正在刷新…"))
                } else if let warning = store.report?.warning {
                    Text(language.text(warning)).foregroundStyle(palette.low)
                }
                Spacer()
                if let report = store.report { Text(language.text("快照  ") + language.localTime(report.generated_at)) }
            }
            .font(InstrumentType.face(12)).foregroundStyle(palette.muted)
            .padding(.horizontal, 20).padding(.vertical, 8)
        }
        .font(InstrumentType.face(14))
        .foregroundStyle(palette.ink)
        .background(palette.surface)
        .environment(\.locale, language.locale)
        .tint(palette.accent).accentColor(palette.accent)
    }
}

private struct SettingsView: View {
    let store: ReportStore
    @AppStorage("language") private var language = AppLanguage.chinese
    @AppStorage("menuMetric") private var metric = "5h"
    @State private var interval = String(ReportStore.refreshSeconds)
    @FocusState private var editingInterval: Bool

    private func saveInterval() {
        if let seconds = Int(interval.trimmingCharacters(in: .whitespacesAndNewlines)),
           seconds > 0, seconds != ReportStore.refreshSeconds {
            UserDefaults.standard.set(seconds, forKey: "refreshSeconds")
        }
        interval = String(ReportStore.refreshSeconds)
    }

    var body: some View {
        ScrollViewReader(content: form)
    }

    private func form(_ scroll: ScrollViewProxy) -> some View {
        Form {
            Picker("语言 / Language", selection: $language) {
                Text("简体中文").tag(AppLanguage.chinese)
                Text("English").tag(AppLanguage.english)
            }
            Section(language.text("菜单栏")) {
                Picker(language.text("显示"), selection: $metric) {
                    Text(language.text("5 小时余量")).tag("5h")
                    Text(language.text("周额度余量")).tag("week")
                    Text(language.text("今日 Token")).tag("tokens")
                }
                LabeledContent(language.text("刷新间隔")) {
                    TextField(language.text("秒数"), text: $interval)
                        .labelsHidden()
                        .textFieldStyle(.roundedBorder).multilineTextAlignment(.trailing)
                        .frame(width: 80).focused($editingInterval)
                        .onSubmit(saveInterval)
                        .onChange(of: editingInterval) { if !$0 { saveInterval() } }
                        .accessibilityLabel(language.text("刷新间隔（秒）"))
                        .help(language.text("请输入正整数秒数"))
                    Text(language.text("秒"))
                }
                .onDisappear(perform: saveInterval)
            }
            WeightSettings(store: store, scroll: scroll)
            Section(language.text("数据来源")) {
                Text(language.text("从本机 Codex 日志和已保存的额度读数统计。"))
                    .foregroundStyle(.secondary)
                Text(language.text("ChatGPT 聊天和其他设备的 Token 不计入本机用量。"))
                    .foregroundStyle(.secondary)
                Button(language.text("打开数据目录")) { NSWorkspace.shared.open(Collector.folder) }
            }
            Button(language.text("退出 Dialga")) { NSApp.terminate(nil) }.keyboardShortcut("q")
        }
        .formStyle(.grouped)
        .scrollContentBackground(.hidden)
    }
}

private struct UsageView: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let rows: [Activity]
    let hourly: Bool
    @State private var model = ""
    @State private var effort = ""
    @State private var mode = ""

    var body: some View {
        let models = Set(rows.map(\.model))
        let efforts = Set(rows.map(\.effort))
        let modes = Set(rows.map(\.mode))
        let filtered = rows.filter {
            (!models.contains(model) || $0.model == model)
                && (!efforts.contains(effort) || $0.effort == effort)
                && (!modes.contains(mode) || $0.mode == mode)
        }
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                HStack(spacing: 12) {
                    selector(.model, models, $model)
                    selector(.effort, efforts, $effort)
                    selector(.mode, modes, $mode).help(language.text("Codex 本机请求设置"))
                    Spacer()
                    if !model.isEmpty || !effort.isEmpty || !mode.isEmpty {
                        Button(language.text("清除筛选")) { model = ""; effort = ""; mode = "" }
                    }
                }
                if filtered.isEmpty {
                    Text(language.text("没有匹配的用量")).foregroundStyle(.secondary)
                } else {
                    Summary(rows: filtered)
                    Divider()
                    Trend(rows: filtered, hourly: hourly)
                    Divider()
                    Breakdown(rows: filtered)
                }
            }
            .padding(22)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func selector(_ dimension: Dimension, _ options: Set<String>, _ value: Binding<String>) -> some View {
        Picker(language.text(dimension.rawValue), selection: Binding(get: {
            options.contains(value.wrappedValue) ? value.wrappedValue : ""
        }, set: { value.wrappedValue = $0 })) {
            Text(dimension == .model ? language.text("全部模型") : dimension == .effort ? language.text("全部 Effort") : language.text("全部速度档位")).tag("")
            ForEach(options.sorted(), id: \.self) {
                Text(dimension == .mode ? language.tier($0) : language.known($0)).tag($0)
            }
        }
        .labelsHidden().fixedSize().frame(maxWidth: dimension == .model ? 200 : 150, alignment: .leading)
    }
}

private struct Summary: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let rows: [Activity]

    var body: some View {
        let value = Metrics(rows)
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline, spacing: 16) {
                Text(countText(value.tokens)).font(InstrumentType.face(32))
                    .help(value.tokens.formatted() + language.text(" Token"))
                    .accessibilityLabel(value.tokens.formatted())
                Text(language.text("Token")).foregroundStyle(.secondary)
                Spacer()
                Text(language.text("请求数 %@", value.requests.formatted())).foregroundStyle(.secondary)
            }
            LazyVGrid(columns: Array(repeating: GridItem(.flexible()), count: 4), alignment: .leading, spacing: 12) {
                metric(language.text("输入"), value.requests == 0 ? nil : value.input)
                metric(language.text("输出"), value.requests == 0 ? nil : value.output)
                metric(language.text("推理"), value.reasoningSamples == 0 ? nil : value.reasoning)
                metric(language.text("缓存读取"), value.cacheSamples == 0 ? nil : value.read)
                metric(language.text("命中率"), text: value.hit).help(value.cacheHelp(language))
                metric(language.text("首字延迟 TTFT"), text: value.ttftDisplay).help(value.ttftHelp(language))
                metric(language.text("输出 t/s"), text: value.generation.display).help(value.generationHelp(language))
                metric(language.text("含等待 t/s"), text: value.elapsed.display).help(value.elapsedHelp(language))
            }
            if rows.contains(where: { $0.discontinuous == true }) {
                Text(language.text("部分会话的累计计数不连续，按可核对的单次用量统计。")).font(.caption).foregroundStyle(.secondary)
            }
            if value.retained > 0 || value.cacheSamples < value.requests || value.reasoningSamples < value.requests {
                Text(coverage(value)).font(.caption).foregroundStyle(.secondary)
            }
        }
        .textSelection(.enabled)
    }

    private func coverage(_ value: Metrics) -> String {
        var notes: [String] = []
        if value.retained > 0 { notes.append(language.text("仅有账本总量 %@ Token", value.retained.formatted())) }
        if value.cacheSamples < value.requests { notes.append(language.text("缓存记录 %@/%@", value.cacheSamples.formatted(), value.requests.formatted())) }
        if value.reasoningSamples < value.requests { notes.append(language.text("推理记录 %@/%@", value.reasoningSamples.formatted(), value.requests.formatted())) }
        return notes.joined(separator: " · ")
    }

    private func metric(_ name: String, _ value: Int?) -> some View {
        metric(name, text: value.map(countText) ?? "—")
            .help(value.map { $0.formatted() + language.text(" Token") } ?? language.text("缺少记录"))
    }

    private func metric(_ name: String, text: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(name).font(InstrumentType.face(12)).foregroundStyle(.secondary)
            Text(text).font(InstrumentType.face(19))
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
}

private enum Dimension: String, CaseIterable {
    case model = "模型", effort = "Effort", mode = "速度档位", combined = "组合"

    func key(_ row: Activity, language: AppLanguage) -> String {
        switch self {
        case .model: return language.known(row.model)
        case .effort: return language.known(row.effort)
        case .mode: return language.tier(row.mode)
        case .combined: return [language.known(row.model), language.known(row.effort), language.tier(row.mode)].joined(separator: " · ")
        }
    }
}

private struct Breakdown: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let rows: [Activity]
    @State private var dimension = Dimension.model
    var expanded = true
    @State private var sort = UsageMetric.tokens
    @State private var descending = true
    @State private var speed = UsageMetric.generation

    private func header(_ column: UsageMetric) -> some View {
        let active = sort == column
        return Button {
            descending = active ? !descending : true
            sort = column
        } label: {
            HStack(spacing: 3) {
                if active {
                    Image(systemName: descending ? "chevron.down" : "chevron.up").font(.caption2)
                }
                Text(language.text(column.rawValue))
            }
            .padding(.vertical, 2).contentShape(Rectangle())
            .foregroundColor(active ? .accentColor : .secondary)
        }
        .buttonStyle(.plain)
        .accessibilityLabel(language.text(column.rawValue))
        .accessibilityValue(active ? (descending ? language.text("降序") : language.text("升序")) : "")
        .help(language.text(active && descending ? "按%@升序排列" : "按%@降序排列", language.text(column.rawValue)))
    }

    private func count(_ amount: Int, known: Int) -> some View {
        Text(known > 0 ? countText(amount) : "—").help(known > 0 ? amount.formatted() : language.text("缺少记录"))
    }

    var body: some View {
        let totals = Dictionary(grouping: rows) { dimension.key($0, language: language) }.mapValues {
            (model: language.known($0[0].model), metrics: Metrics($0))
        }
        let groups = sort.sorted(totals.mapValues(\.metrics), descending: descending)
        let showPareto = expanded && dimension == .combined
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Picker(language.text("分组"), selection: $dimension) {
                    ForEach(Dimension.allCases, id: \.self) { Text(language.text($0.rawValue)).tag($0) }
                }.labelsHidden().pickerStyle(.segmented).fixedSize()
                if showPareto {
                    Spacer()
                    Picker(language.text("横轴速度"), selection: $speed) {
                        ForEach([UsageMetric.generation, .elapsed], id: \.self) { Text(language.text($0.rawValue)).tag($0) }
                    }.labelsHidden().pickerStyle(.segmented).fixedSize()
                }
            }
            if showPareto {
                ParetoChart(groups: totals, speed: speed)
                Divider()
            }
            Grid(alignment: .trailing, horizontalSpacing: 10, verticalSpacing: 10) {
                GridRow {
                    Text(language.text(dimension.rawValue)).foregroundStyle(.secondary).frame(maxWidth: .infinity, alignment: .leading)
                    header(.tokens)
                    if expanded {
                        header(.input)
                        header(.output)
                        header(.reasoning)
                    }
                    header(.read)
                    header(.cache)
                    header(.ttft)
                    header(.generation)
                    header(.elapsed)
                }
                ForEach(groups, id: \.key) { name, value in
                    Divider()
                    GridRow {
                        Text(name).fixedSize(horizontal: false, vertical: true).frame(maxWidth: .infinity, alignment: .leading).help(name)
                        Text(countText(value.tokens)).help(value.tokens.formatted() + language.text(" Token"))
                            .accessibilityLabel(value.tokens.formatted())
                        if expanded {
                            count(value.input, known: value.requests)
                            count(value.output, known: value.requests)
                            count(value.reasoning, known: value.reasoningSamples)
                        }
                        Text(value.cacheSamples > 0 ? countText(value.read) : "—").help(value.cacheHelp(language))
                        Text(value.hit).help(value.cacheHelp(language))
                        Text(value.ttftDisplay).help(value.ttftHelp(language))
                        Text(value.generation.display).help(value.generationHelp(language))
                        Text(value.elapsed.display).help(value.elapsedHelp(language))
                    }.textSelection(.enabled)
                }
            }.font(InstrumentType.face(13))
        }
    }
}

private struct ModelTokenPie: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let models: [ModelUsage]
    @Environment(\.colorScheme) private var scheme

    private func color(_ index: Int) -> Color {
        let dark = scheme == .dark
        if index == 0 { return InstrumentPalette(dark: dark).accent }
        return Color(hue: (Double(index) * 0.618 + 0.46).truncatingRemainder(dividingBy: 1),
                     saturation: dark ? 0.45 : 0.61, brightness: dark ? 0.93 : 0.72)
    }

    var body: some View {
        let total = models.reduce(0) { $0 + $1.tokens }
        HStack(spacing: 12) {
            Canvas { context, size in
                let center = CGPoint(x: size.width / 2, y: size.height / 2)
                var start = -90.0
                for (index, model) in models.enumerated() {
                    let angle = 360 * Double(model.tokens) / Double(total)
                    var slice = Path()
                    slice.move(to: center)
                    slice.addRelativeArc(center: center, radius: center.x, startAngle: .degrees(start), delta: .degrees(angle))
                    slice.closeSubpath()
                    context.fill(slice, with: .color(color(index)))
                    start += angle
                }
            }
            .frame(width: 96, height: 96).accessibilityHidden(true)
            Grid(alignment: .trailing, horizontalSpacing: 8, verticalSpacing: 8) {
                ForEach(Array(models.enumerated()), id: \.element.model) { index, model in
                    let share = percent(100 * Double(model.tokens) / Double(total))
                    let detail = model.model + " · " + model.tokens.formatted() + language.text(" Token") + " · " + share
                    GridRow {
                        HStack(spacing: 6) {
                            Circle().fill(color(index)).frame(width: 9, height: 9)
                            Text(model.model)
                        }.gridColumnAlignment(.leading)
                        Text(countText(model.tokens))
                        Text(share).foregroundStyle(.secondary)
                    }
                    .help(detail).accessibilityElement(children: .ignore).accessibilityLabel(detail)
                }
            }.font(InstrumentType.face(13))
        }
    }
}

private struct SessionsView: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let rows: [Activity]
    @State private var project: String?
    @State private var workspace: String?
    @State private var session: String?
    @State private var search = ""

    var body: some View {
        let projects = Dictionary(grouping: rows, by: \.project)
        let projectRows = project.flatMap { projects[$0] } ?? rows
        let workspaces = Dictionary(grouping: projectRows, by: \.workspacePath)
        let current = workspace.flatMap { workspaces[$0] } ?? projectRows
        let sessions = Dictionary(grouping: current, by: \.session)
        let showWorkspaces = project != nil && workspace == nil && workspaces.count > 1
        let showSessions = project != nil && !showWorkspaces
        let selected = showSessions ? session.flatMap { sessions[$0] } : nil
        let displayed = selected ?? current
        let models = ModelUsage.distribution(displayed, language: language)
        let listing = project == nil ? projects : showWorkspaces ? workspaces : sessions
        let visible = listing.filter { key, items in
            search.isEmpty || key.localizedCaseInsensitiveContains(search)
                || items.contains { $0.session.localizedCaseInsensitiveContains(search)
                    || ($0.cwd ?? $0.workspacePath).localizedCaseInsensitiveContains(search) }
        }
        let totals = visible.mapValues { Metrics($0).tokens }
        let latest = visible.mapValues { $0.compactMap(\.last_at).max() ?? 0 }
        let keys = visible.keys.sorted { a, b in
            if showWorkspaces, a != b, a == project || b == project { return a == project }
            if showSessions { return (latest[a] ?? 0) > (latest[b] ?? 0) }
            return (totals[a] ?? 0) > (totals[b] ?? 0)
        }
        return HStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 10) {
                if let path = project {
                    Button {
                        if workspace != nil { workspace = nil } else { project = nil }
                        session = nil
                        search = ""
                    } label: {
                        Label(workspace == nil ? language.text("全部项目") : (path as NSString).lastPathComponent,
                              systemImage: "chevron.left").lineLimit(1)
                    }.buttonStyle(.plain).foregroundColor(.accentColor)
                }
                TextField(showSessions ? language.text("搜索会话 ID") : language.text("搜索路径或会话 ID"), text: $search)
                    .textFieldStyle(.roundedBorder)
                Button { session = nil } label: {
                    HStack {
                        if project == nil { Text(language.text("项目数 %@", projects.count.formatted())) }
                        else if workspace != nil { Text(language.text("工作区 · 会话数 %@", sessions.count.formatted())) }
                        else { Text(language.text("项目 · 会话数 %@", sessions.count.formatted())) }
                        Spacer()
                        Text(countText(Metrics(current).tokens))
                    }.contentShape(Rectangle())
                }.buttonStyle(.plain).foregroundColor(.accentColor)
                Divider()
                ScrollView {
                    LazyVStack(spacing: 5) {
                        if keys.isEmpty { Text(language.text("没有匹配的记录")).foregroundStyle(.secondary) }
                        ForEach(keys, id: \.self) { key in
                            Button {
                                if showSessions { session = key; return }
                                if showWorkspaces { workspace = key } else { project = key }
                                session = nil
                                if !listing[key, default: []].contains(where: { $0.session.localizedCaseInsensitiveContains(search) }) {
                                    search = ""
                                }
                            } label: {
                                VStack(alignment: .leading, spacing: 5) {
                                    HStack {
                                        if showSessions {
                                            Text(language.known(key)).font(InstrumentType.face(12))
                                        } else if showWorkspaces {
                                            Text(key == project ? language.text("主工作区") : (key as NSString).lastPathComponent + language.text(" 工作区"))
                                        } else {
                                            Text(key.isEmpty ? language.text("未知项目") : (key as NSString).lastPathComponent)
                                        }
                                        Spacer(minLength: 8)
                                        Text(countText(totals[key] ?? 0)).fixedSize()
                                    }
                                    if !showSessions {
                                        Text(language.known(key)).font(InstrumentType.face(12)).foregroundStyle(.secondary)
                                    } else if let stamp = latest[key], stamp > 0 {
                                        Text(language.localTime(stamp)).font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                                .lineLimit(1).truncationMode(.middle)
                                .padding(9)
                                .background(RoundedRectangle(cornerRadius: 6)
                                    .fill(Color.accentColor.opacity(session == key ? 0.15 : 0.04)))
                                .contentShape(Rectangle())
                            }.buttonStyle(.plain).help(language.known(key) + " · " + (totals[key] ?? 0).formatted() + language.text(" Token"))
                        }
                    }
                }
            }
            .padding(14).frame(width: 260)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    Text(project.map(language.known) ?? language.text("全部项目")).textSelection(.enabled)
                    if showSessions, let path = selected?.first?.cwd ?? current.first?.workspacePath, path != project {
                        Text(path).textSelection(.enabled).foregroundStyle(.secondary)
                    }
                    if selected != nil { Text(language.known(session ?? "")).textSelection(.enabled).foregroundStyle(.secondary) }
                    ViewThatFits(in: .horizontal) {
                        if !models.isEmpty {
                            HStack(spacing: 16) {
                                Summary(rows: displayed).frame(minWidth: 356)
                                ModelTokenPie(models: models).fixedSize()
                            }
                        }
                        VStack(alignment: .leading, spacing: 16) {
                            Summary(rows: displayed)
                            if !models.isEmpty { ModelTokenPie(models: models) }
                        }
                    }
                    Divider()
                    Breakdown(rows: displayed, expanded: false)
                }.padding(20)
            }
        }
        .onChange(of: Set(projects.keys)) {
            if let project, !$0.contains(project) { self.project = nil; workspace = nil; session = nil }
        }
        .onChange(of: Set(workspaces.keys)) {
            if let workspace, !$0.contains(workspace) || $0.count == 1 { self.workspace = nil; session = nil }
        }
        .onChange(of: Set(keys)) { if let session, !showSessions || !$0.contains(session) { self.session = nil } }
    }
}

private extension UsageMetric {
    func trendLabel(_ language: AppLanguage) -> String {
        switch self {
        case .cache: return language.text("缓存命中率")
        case .ttft: return "TTFT (s)"
        default: return language.text(rawValue)
        }
    }

    func display(_ value: Double, language: AppLanguage) -> String {
        if self == .tokens { return (Int(exactly: value).map(countText) ?? value.formatted()) + language.text(" Token") }
        if self == .ttft { return Metrics.delayText(value) }
        return String(format: "%.1f", value) + (self == .cache ? "%" : " t/s")
    }
}

private struct Trend: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let rows: [Activity]
    let hourly: Bool
    @State private var metric = UsageMetric.tokens
    @State private var hover: Date?

    var body: some View {
        let buckets = Dictionary(grouping: rows) { hourly ? $0.date : Calendar.current.startOfDay(for: $0.date) }
        let points = buckets.mapValues(Metrics.init).compactMapValues(metric.value).sorted { $0.key < $1.key }
        let focus = points.first { $0.key == hover } ?? points.last
        let detail = focus.map { point in
            metric == .tokens ? point.value.formatted(.number.precision(.fractionLength(0))) + language.text(" Token") : metric.display(point.value, language: language)
        } ?? metric.trendLabel(language)
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Picker(language.text("趋势"), selection: $metric) {
                    ForEach([UsageMetric.tokens, .cache, .ttft, .generation, .elapsed], id: \.self) {
                        Text($0.trendLabel(language)).tag($0)
                    }
                }.labelsHidden().pickerStyle(.segmented).fixedSize()
                Spacer()
                if let focus {
                    Text(focus.key.formatted(Date.FormatStyle(date: .abbreviated, time: hourly ? .shortened : .omitted).locale(language.locale)))
                    Text(metric.display(focus.value, language: language)).foregroundColor(.accentColor)
                        .help(detail).accessibilityLabel(detail)
                }
            }
            if points.isEmpty {
                Text(language.text("所选范围缺少有效样本")).frame(maxWidth: .infinity, minHeight: 105)
            } else {
                Chart(points, id: \.key) { point in
                    BarMark(x: .value(language.text("时间"), point.key, unit: hourly ? .hour : .day),
                            y: .value(metric.trendLabel(language), point.value))
                        .foregroundStyle(Color.accentColor.opacity(hover == point.key ? 1 : 0.72))
                        .cornerRadius(2)
                }
                .chartYAxis {
                    AxisMarks(position: .leading, values: .automatic(desiredCount: 4)) { tick in
                        AxisGridLine()
                        AxisValueLabel {
                            if let number = tick.as(Double.self) {
                                if metric == .tokens, let tokens = Int(exactly: number) {
                                    Text(countText(tokens))
                                } else {
                                    Text(number.formatted(.number.notation(.compactName).locale(language.locale)))
                                }
                            }
                        }
                    }
                }
                .chartXAxis {
                    AxisMarks(values: .automatic(desiredCount: 7)) { value in
                        AxisValueLabel {
                            if let date = value.as(Date.self) {
                                Text(hourly ? date.formatted(.dateTime.hour().minute().locale(language.locale)) : date.formatted(.dateTime.month(.twoDigits).day().locale(language.locale)))
                            }
                        }
                    }
                }
                .chartOverlay { proxy in
                    GeometryReader { frame in
                        Color.clear.contentShape(Rectangle()).onContinuousHover { phase in
                            if case let .active(location) = phase,
                               let date: Date = proxy.value(atX: location.x - frame[proxy.plotAreaFrame].minX) {
                                hover = Calendar.current.dateInterval(of: hourly ? .hour : .day, for: date)?.start
                            } else { hover = nil }
                        }
                    }
                }
                .frame(height: 138)
                .help(detail)
            }
        }
    }
}
