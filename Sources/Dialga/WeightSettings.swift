import SwiftUI

struct WeightFormula: View {
    let language: AppLanguage

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .top, spacing: 20) {
                total.frame(maxWidth: .infinity)
                Divider()
                perPoint.frame(maxWidth: .infinity)
            }
            VStack(spacing: 16) {
                total
                perPoint
            }.frame(maxWidth: .infinity)
        }
        .font(InstrumentType.face(13)).lineLimit(nil)
        .fixedSize(horizontal: false, vertical: true)
    }

    private var total: some View {
        VStack(spacing: 6) {
            Text(language.text("加权 Token 总量")).font(.headline)
            Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 3) {
                product("未缓存输入", "输入权重", first: true)
                product("缓存读取", "缓存权重")
                product("输出", "输出权重")
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(language.text("加权 Token = 未缓存输入 × 输入权重 + 缓存读取 × 缓存权重 + 输出 × 输出权重"))
    }

    private func product(_ tokens: String, _ weight: String, first: Bool = false) -> some View {
        GridRow {
            Text(first ? "" : "+").foregroundStyle(.tint)
            Text(language.text(tokens))
            Text("×").foregroundStyle(.tint)
            Text(language.text(weight))
        }
    }

    private var perPoint: some View {
        VStack(spacing: 11) {
            Text(language.text("加权 Token / 1%")).font(.headline)
            VStack(spacing: 7) {
                Text(language.text("加权 Token 总量"))
                Divider().overlay(.secondary)
                Text(language.text("周额度消耗的百分点总和"))
            }.fixedSize()
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(language.text("加权 Token / 1% = 加权 Token 总量 ÷ 同批有效区间的周额度已用百分点增量之和"))
    }
}

struct WeightSettings: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    @Environment(\.colorScheme) private var scheme
    @ObservedObject var store: ReportStore
    let scroll: ScrollViewProxy
    @State private var advanced = false
    @State private var expanded = false
    @State private var showingSource = false

    var body: some View {
        Section {
            disclosure("高级", help: "展开或收起高级设置", isExpanded: $advanced)
                .background {
                    // Keep the shortcut available even when the model row is absent.
                    Button("") {
                        expanded = !advanced || !expanded
                        advanced = true
                    }
                    .keyboardShortcut("m", modifiers: [.command, .shift])
                    .focusable(false).frame(width: 0, height: 0).clipped().accessibilityHidden(true)
                }
                .onChange(of: advanced) { if $0 { scroll.scrollTo("modelWeights", anchor: expanded ? .center : nil) } }
        }
        if advanced { weightSection }
    }

    private func disclosure(_ title: String, help: String, isExpanded: Binding<Bool>) -> some View {
        let row = Button { isExpanded.wrappedValue.toggle() } label: {
            HStack(spacing: 7) {
                Image(systemName: isExpanded.wrappedValue ? "chevron.down" : "chevron.right")
                    .font(.system(size: 11, weight: .semibold)).frame(width: 12)
                    .accessibilityHidden(true)
                Text(language.text(title))
            }
            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
            .padding(.horizontal, 10)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        // Give the form one scroll target across the keyboard availability branches.
        return VStack {
            if #available(macOS 14, *) {
                row.focusable().onKeyPress(keys: [.space, .return], phases: .down) { key in
                    guard key.modifiers.isEmpty else { return .ignored }
                    isExpanded.wrappedValue.toggle()
                    return .handled
                }
            } else {
                row
            }
        }
        // Include the grouped form's insets in the button's hit area.
        .padding(-10)
        .help(language.text(help))
        .accessibilityValue(language.text(isExpanded.wrappedValue ? "已展开" : "已折叠"))
    }

    private var weightSection: some View {
        let palette = InstrumentPalette(dark: scheme == .dark)
        return Section {
            WeightFormula(language: language)
            disclosure("模型权重", help: "展开或收起模型权重", isExpanded: $expanded)
                .id("modelWeights")
                .onChange(of: expanded) { if $0 { scroll.scrollTo("modelWeights", anchor: .center) } }
            if expanded {
                Grid(alignment: .trailing, horizontalSpacing: 16, verticalSpacing: 6) {
                    GridRow {
                        Text(language.text("模型")).gridColumnAlignment(.leading)
                        Text(language.text("来源")).gridColumnAlignment(.leading)
                        Text(language.text("未缓存输入"))
                        Text(language.text("缓存读取"))
                        Text(language.text("输出"))
                    }.foregroundStyle(palette.muted)
                    ForEach(store.weights.keys.sorted { $0.localizedStandardCompare($1) == .orderedDescending }, id: \.self) { model in
                        if let row = store.weights[model] {
                            GridRow {
                                Text(model).lineLimit(nil).fixedSize(horizontal: false, vertical: true)
                                    .frame(maxWidth: .infinity, alignment: .leading).help(model)
                                Text(language.text(row.source(for: model))).foregroundStyle(palette.muted)
                                field(model, row, \.input, language.text("未缓存输入"))
                                field(model, row, \.cached, language.text("缓存读取"))
                                field(model, row, \.output, language.text("输出"))
                            }
                        }
                    }
                }.padding(.vertical, 6)
            }
        } header: {
            HStack(spacing: 5) {
                Text(language.text("加权 Token"))
                Button { showingSource.toggle() } label: {
                    Image(systemName: "exclamationmark.circle").frame(width: 20, height: 20).contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(language.text("计算方法与权重来源"))
                .help(language.text("计算方法与权重来源"))
                .popover(isPresented: $showingSource) { source }
            }
        }
    }

    private func field(_ model: String, _ row: QuotaWeights, _ key: WritableKeyPath<QuotaWeights, Double>,
                       _ title: String) -> some View {
        WeightField(label: model + " · " + title, value: row[keyPath: key],
                    hint: language.text("请输入大于或等于 0 的有限数值。按回车或移开焦点保存。")) {
            store.saveWeight($0, for: model, field: key)
        }
    }

    private var source: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(language.text("加权 Token 计算方法")).font(.headline)
            Text(language.text("未缓存输入等于总输入减去缓存读取，输出包含推理。加权 Token 和周额度消耗只累计同一组有效区间。原始效率和加权效率共用分母。"))
            Text(language.text("默认权重来源")).font(.headline)
            Text(language.text("官方比例取自各模型的标准速度费率。未缓存输入、缓存读取和输出费率分别除以该模型的未缓存输入费率。"))
            Link(destination: QuotaWeights.pricingURL) {
                Text(language.text("查看 OpenAI 官方 Token 费率")).underline().foregroundColor(.accentColor)
            }
            Text(language.text("未收录的模型使用 Dialga 默认权重 1、0.1 和 5。自定义权重适用于该模型的全部历史记录和每日趋势。"))
            Text(language.text("标准档和 Fast 共用同一组权重。加权 Token 仅供比较，不能据此推算订阅扣费。"))
                .foregroundStyle(InstrumentPalette(dark: scheme == .dark).muted)
        }
        .font(InstrumentType.face(13)).lineSpacing(2).lineLimit(nil)
        .frame(width: 360, alignment: .leading).fixedSize(horizontal: false, vertical: true)
        .padding(16)
    }
}

private struct WeightField: View {
    let label: String
    let value: Double
    let hint: String
    let save: (String) -> Void
    @State private var draft: String?
    @FocusState private var focused: Bool

    private func commit() {
        guard let draft else { return }
        save(draft)
        self.draft = nil
    }

    var body: some View {
        let invalid = draft.map { QuotaWeights.parse($0) == nil } ?? false
        TextField(label, text: Binding(get: { draft ?? QuotaWeights.text(value) }, set: { draft = $0 }))
            .labelsHidden().accessibilityHint(hint).help(hint)
            .textFieldStyle(.roundedBorder).multilineTextAlignment(.trailing)
            .foregroundColor(invalid ? .red : .primary).monospacedDigit()
            .frame(width: 104).focused($focused)
            .onSubmit(commit)
            .onChange(of: focused) { if !$0 { commit() } }
            .onDisappear(perform: commit)
    }
}
