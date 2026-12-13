import SwiftUI

struct QuotaMonitorView: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let report: UsageReport
    let weights: [String: QuotaWeights]
    @State private var pool = "week"
    @State private var plan: String?
    @State private var selection: String?
    @State private var choices = WeeklyPlan.saved()
    @State private var checked: Set<String>?

    var body: some View {
        let weekly = WeeklyQuota(report, pool: pool, plan: plan, choices: choices)
        let rows = weekly.history
        let selected = rows.first { $0.id == selection } ?? rows.first
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 16) {
                if let item = weekly.live, let used = item.used_percent, let reset = item.resets_at {
                    VStack(alignment: .leading, spacing: 4) {
                        Text([quotaPlan(item.plan), language.windowName(item.window)].compactMap { $0 }.joined(separator: " · "))
                            .foregroundStyle(.secondary)
                        Text(language.text("已用 %@  /  剩余 %@", percent(used), percent(100 - used))).font(InstrumentType.face(17))
                        Text(language.text("%@ 重置", language.localTime(reset))).font(.caption).foregroundStyle(.secondary)
                    }.help(item.observed_at.map { language.text("读数 ") + language.localTime($0) } ?? "")
                    if let usage = weekly.liveUsage {
                        if usage.multiplier == nil {
                            if weekly.sections.first?.unit != usage.unit {
                                Text(language.text("周倍率未核实，按本档位单独统计。")).font(.caption).foregroundStyle(.secondary)
                            }
                        } else if quotaPlanID(item.plan) != "plus" {
                            Text(language.text("折合 %@ × Plus 周 1%%", usage.points.formatted())).font(.headline)
                        }
                    }
                } else {
                    Text(language.text("没有有效的周额度读数")).foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
                if weekly.pools.count > 1 {
                    Picker(language.text("额度池"), selection: Binding(get: { weekly.window }, set: {
                        pool = $0
                        filter(nil)
                    })) {
                        Text(language.text("主额度")).tag("week")
                        Text(language.text("备用额度")).tag("reserve_week")
                    }.labelsHidden().pickerStyle(.segmented).fixedSize()
                }
                if !weekly.plans.isEmpty {
                    Picker(language.text("套餐"), selection: Binding(get: { weekly.plan }, set: filter)) {
                        Text(language.text("全部")).tag(String?.none)
                        ForEach(weekly.plans, id: \.self) { key in
                            Text(key.isEmpty ? language.text("未知套餐") : key).tag(Optional(key))
                        }
                    }.labelsHidden().fixedSize()
                }
            }.padding(.horizontal, 20).padding(.vertical, 12)
            Divider()
            if let selected {
                GeometryReader { frame in
                    ScrollViewReader { scroll in
                        ScrollView {
                            if weekly.hasUnknown {
                                guide(weekly, scroll: scroll)
                            }
                            if weekly.sections.isEmpty {
                                Text(language.text("缺少可归到同一模型的连续周额度读数。"))
                                    .foregroundStyle(.secondary).padding()
                            }
                            ForEach(weekly.sections, id: \.unit) { section in
                                QuotaEfficiencyView(title: weekly.heading(for: section.unit, language: language),
                                                    unit: section.unit, samples: section.samples, weights: weights)
                                    .padding(.horizontal, 20).padding(.vertical, 12)
                            }
                            Divider()
                            history(weekly, selected: selected)
                                .frame(height: min(490, frame.size.height))
                                .id("history")
                        }
                        .id(weekly.window).id(weekly.plan)
                        .onChange(of: choices) { _ in scroll.scrollTo("history", anchor: .top) }
                    }
                }
            } else {
                Text(language.text("没有可核对的周额度历史")).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .onChange(of: weekly.plan) { value in
            plan = value
            checked = nil
        }
        .onChange(of: weekly.window) { _ in checked = nil }
        .onChange(of: weekly.editableKeys) { keys in
            if keys.isEmpty { checked = nil } else { checked?.formIntersection(keys) }
        }
    }

    private func filter(_ value: String?) {
        plan = value
        selection = nil
        checked = nil
    }

    private func guide(_ weekly: WeeklyQuota, scroll: ScrollViewProxy) -> some View {
        HStack(spacing: 12) {
            if weekly.plan == "" {
                Button { scroll.scrollTo("history", anchor: .top) } label: {
                    Label(language.text("历史周期"), systemImage: "arrow.down")
                }
                Text(language.text(weekly.editableKeys.isEmpty
                                   ? "缺少账号或周期标识，仅供查看。"
                                   : "点「多选」，勾选使用同一套餐的周，再选套餐并应用。"))
            } else {
                Button(language.text("筛选未知")) { filter("") }
                Text(language.text("部分周缺少套餐信息。"))
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 20).padding(.top, 12)
    }

    private func history(_ weekly: WeeklyQuota, selected: CodexQuotaCycle) -> some View {
        let rows = weekly.history
        let maximum = rows.compactMap(\.tokens).max() ?? 0
        return HStack(alignment: .top, spacing: 0) {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text(language.text("历史周期")).font(.headline).accessibilityAddTraits(.isHeader)
                    Spacer()
                    if checked != nil {
                        Button(language.text("取消")) { checked = nil }
                            .keyboardShortcut(.cancelAction)
                    } else if !weekly.editableKeys.isEmpty {
                        Button(language.text("多选")) { checked = [] }
                    }
                }
                HStack {
                    Text(language.text("官方已用"))
                    Spacer()
                    Text(language.text("截至读数的 Token"))
                }.font(.caption).foregroundStyle(.secondary).padding(.horizontal, 8)
                ScrollViewReader { list in
                    ScrollView {
                        LazyVStack(spacing: 6) {
                            ForEach(rows) { cycle in
                                let key = cycle.planKey
                                let active = checked.map { keys in key.map(keys.contains) == true } ?? (selected.id == cycle.id)
                                let row = QuotaComparisonRow(cycle: cycle, current: cycle.id == weekly.liveCycleID,
                                                             maxTokens: maximum, selected: active)
                                if checked != nil, let key, weekly.editableKeys.contains(key) {
                                    Toggle(isOn: Binding(get: { checked?.contains(key) == true }, set: { on in
                                        if on { checked?.insert(key) } else { checked?.remove(key) }
                                    })) { row }
                                    .toggleStyle(.checkbox)
                                    .accessibilityLabel(quotaPeriod(cycle, language: language))
                                } else {
                                    Button { selection = cycle.id } label: { row }
                                        .buttonStyle(.plain)
                                        .disabled(checked != nil)
                                        .accessibilityAddTraits(active ? .isSelected : [])
                                }
                            }
                        }
                    }
                    .onAppear { if let selection { list.scrollTo(selection, anchor: .center) } }
                }
            }.padding(14).frame(width: checked == nil ? 328 : 360)
            Divider()
            ScrollView {
                if let checked {
                    let keys = checked.intersection(weekly.editableKeys)
                    BatchPlanEditor(count: keys.count, total: weekly.editableKeys.count,
                                    canRestore: keys.contains { choices[$0] != nil },
                                    selectAll: { self.checked = keys == weekly.editableKeys ? [] : weekly.editableKeys },
                                    apply: { apply($0, to: keys, in: weekly) })
                        .padding(20).frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    QuotaCycleDetails(cycle: selected, weekly: weekly, choice: choice(for: selected, in: weekly))
                        .id(selected.id)
                        .padding(20).frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }
    }

    private func choice(for cycle: CodexQuotaCycle, in weekly: WeeklyQuota) -> Binding<WeeklyPlan?> {
        guard let key = cycle.planKey else { return .constant(nil) }
        return Binding(get: { choices[key] }, set: { apply($0, to: [key], in: weekly) })
    }

    private func apply(_ value: WeeklyPlan?, to keys: Set<String>, in weekly: WeeklyQuota) {
        let visible = keys.intersection(weekly.editableKeys)
        guard let first = weekly.history.first(where: { $0.planKey.map(visible.contains) == true }) else { return }
        choices = weekly.assigning(value, to: visible, in: choices)
        WeeklyPlan.save(choices)
        checked = nil
        selection = first.id
        if weekly.plan != nil {
            plan = quotaPlan(value?.rawValue) ?? (first.plus_evidence?.complete == true ? "Plus" : "")
        }
    }
}

private struct BatchPlanEditor: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    @State private var plan: WeeklyPlan?
    let count, total: Int
    let canRestore: Bool
    let selectAll: () -> Void
    let apply: (WeeklyPlan?) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text(language.text("已选 %@ 周", count.formatted())).font(.headline)
                Button(language.text(count == total ? "清空选择" : "全选"), action: selectAll)
                    .help(language.text("仅限当前筛选中可编辑的周期。"))
                    .accessibilityHint(language.text("仅限当前筛选中可编辑的周期。"))
            }
            Picker(language.text("套餐"), selection: $plan) {
                Text(language.text("选择套餐")).tag(WeeklyPlan?.none)
                ForEach(WeeklyPlan.allCases, id: \.self) { plan in
                    Text(plan.title).tag(Optional(plan))
                }
            }.fixedSize()
            HStack {
                Button(language.text("应用")) { apply(plan) }
                    .buttonStyle(.borderedProminent).disabled(count == 0 || plan == nil)
                Button(language.text("恢复自动")) { apply(nil) }.disabled(!canRestore)
            }
            Text(language.text("仅补齐所选周缺少套餐的读数，保留官方套餐。"))
                .font(.caption).foregroundStyle(.secondary)
        }
    }
}

private struct QuotaComparisonRow: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let cycle: CodexQuotaCycle
    let current: Bool
    let maxTokens: Int
    let selected: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 4) {
                Text(quotaPeriod(cycle, language: language)).font(.caption.weight(.semibold))
                Spacer(minLength: 0)
                Text(plan + " · " + status).font(.caption2).foregroundStyle(.secondary)
            }
            if let gap = cycle.gap_before, gap >= 300 {
                Text(language.text("距上窗结束 %@ · 无观测窗口", language.quotaDuration(gap))).font(.caption2).foregroundStyle(.secondary)
            }
            HStack(spacing: 12) {
                valueBar(percent(cycle.used_percent), fraction: cycle.used_percent / 100, tint: .accentColor)
                valueBar(quotaTokens(cycle.tokens), fraction: Double(cycle.tokens ?? 0) / Double(max(1, maxTokens)),
                         tint: .teal)
            }
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(selected ? Color.accentColor.opacity(0.13) : Color.secondary.opacity(0.07),
                    in: RoundedRectangle(cornerRadius: 7))
        .contentShape(Rectangle())
        .help(cycle.tokens.map { language.text("读数时 Token %@", $0.formatted()) } ?? language.text("本机 Token 缺少记录"))
    }

    private var plan: String {
        if cycle.planIDs.count > 1 {
            return language.text(cycle.planIDs.contains("") ? "部分套餐未知" : "套餐切换")
        }
        return quotaPlan(cycle.plan) ?? language.text("未知套餐")
    }

    private var status: String {
        if cycle.overlap { return language.text("边界重叠") }
        if cycle.end_at > Date().timeIntervalSince1970 {
            return language.text(current ? "进行中" : "历史读数")
        }
        return cycle.reanchored ? language.text("推定换窗") : language.text("已结束")
    }

    private func valueBar(_ value: String, fraction: Double, tint: Color) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(value).font(.subheadline.weight(.semibold)).monospacedDigit()
            quotaFill(fraction, tint: tint)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct QuotaCycleDetails: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let cycle: CodexQuotaCycle
    let weekly: WeeklyQuota
    @Binding var choice: WeeklyPlan?
    @State private var modelsOpen = true

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(language.windowName(cycle.window) + "  " + quotaPeriod(cycle, language: language)).font(.headline)
            if let key = cycle.planKey, weekly.editableKeys.contains(key) {
                Picker(language.text("套餐"), selection: $choice) {
                    if choice == nil {
                        Text(language.text(cycle.plus_evidence?.complete == true ? "自动（Plus）" : "未知套餐"))
                            .tag(WeeklyPlan?.none)
                    }
                    ForEach(WeeklyPlan.allCases, id: \.self) { plan in
                        Text(plan.title).tag(Optional(plan))
                    }
                    if choice != nil {
                        Divider()
                        Text(language.text("恢复自动")).tag(WeeklyPlan?.none)
                    }
                }
                .pickerStyle(.menu).fixedSize()
                .help(language.text("仅用于本周缺少套餐的读数。"))
            }
            HStack(spacing: 12) {
                metric(language.text("官方已用"), value: percent(cycle.used_percent))
                metric(language.text("剩余"), value: percent(100 - cycle.used_percent))
                metric(language.text("读数时 Token"), value: quotaTokens(cycle.tokens))
                metric(language.text("Token / 1%"), value: quotaRateText(cycle.tokensPerPoint()))
                    .help(language.text("计入效率的 Token ÷ 同期消耗的周额度百分点。"))
            }
            if let usage = cycle.consumption() {
                VStack(alignment: .leading, spacing: 4) {
                    let basis = weekly.heading(for: usage.unit, language: language)
                    Text(language.text("%@ · 消耗 %@ 个百分点", basis, usage.points.formatted()))
                    if let multiplier = usage.multiplier {
                        Text(language.text("计入效率的 Token ÷（官方已用百分点 × 周倍率 %@）", multiplier.formatted()))
                    } else {
                        Text(language.text("计入效率的 Token ÷ 本档位官方已用百分点（周倍率未核实）"))
                    }
                }.font(.caption).foregroundStyle(.secondary)
            } else {
                Text(language.text("无法核实整周效率。可配对的区间仍计入模型统计。"))
                    .font(.caption).foregroundStyle(.secondary)
            }
            Divider()
            LabeledContent(language.text("读数时本机 Token"), value: cycle.tokens?.formatted() ?? "—")
            if let eligible = cycle.efficiencyTokens, eligible != cycle.tokens {
                LabeledContent(language.text("计入效率的 Token（不含自动安全审批）"), value: eligible.formatted())
            }
            LabeledContent(language.text("全窗本机 Token"), value: cycle.window_tokens?.formatted() ?? "—")
            LabeledContent(language.text("末次官方读数"), value: language.localTime(cycle.observed_at))
            LabeledContent(language.text("官方重置时间"), value: language.localTime(cycle.resets_at))
            LabeledContent(language.text("读数距窗口结束"), value: language.quotaDuration(Int(max(0, cycle.end_at - cycle.observed_at))))
            HStack(spacing: 8) {
                Text(cycle.source == "api" ? language.text("Codex 官方接口") : language.text("Codex 会话日志"))
                if let plan = quotaPlan(cycle.plan) { Text(plan) }
            }
            .font(.caption).foregroundStyle(.secondary)
            if !notes.isEmpty {
                Text(notes.joined(separator: " · ")).font(.caption).foregroundStyle(.secondary)
            }
            DisclosureGroup(language.text("截至读数的模型用量 (%@)", cycle.models.count.formatted()), isExpanded: $modelsOpen) {
                modelUsage
                    .padding(.top, 6)
            }
        }
        .font(InstrumentType.face(14))
        .textSelection(.enabled)
    }

    private var notes: [String] {
        var labels: [String] = []
        if cycle.reanchored { labels.append(language.text("按下一窗的开始时间推定提前换窗")) }
        if cycle.overlap { labels.append(language.text("重叠区间不计入效率")) }
        if cycle.conflict == true { labels.append(language.text("读数冲突时重新配对")) }
        if cycle.planIDs.count > 1 {
            labels.append(language.text(cycle.planIDs.contains("") ? "部分套餐未知" : "套餐切换时重新配对读数"))
        }
        if cycle.reset_drift > 0 { labels.append(language.text("同窗重置时间存在偏差")) }
        if let reason = cycle.estimate_reason { labels.append(language.estimate(reason)) }
        if !cycle.account_verified || cycle.unverified_tokens > 0 { labels.append(language.text("部分读数或用量缺少账号标识")) }
        if cycle.retained { labels.append(language.text("包含已保存的历史用量")) }
        if cycle.partial { labels.append(language.text("部分历史用量无法重新对齐")) }
        return labels
    }

    private var modelUsage: some View {
        let models = cycle.models
        let total = cycle.tokens
        return VStack(alignment: .leading, spacing: 7) {
            if models.isEmpty {
                Text(language.text("该区间没有可对齐的本机模型用量"))
                    .font(.caption).foregroundStyle(.secondary)
            }
            ForEach(models, id: \.model) { row in
                HStack(spacing: 9) {
                    Text(language.known(row.model)).lineLimit(1)
                    Spacer(minLength: 4)
                    quotaFill(Double(row.tokens) / Double(max(1, total ?? 0)), tint: .teal)
                        .frame(width: 75)
                    Text(countText(row.tokens)).monospacedDigit()
                        .frame(minWidth: 43, alignment: .trailing)
                }
                .help(row.tokens.formatted() + language.text(" Token"))
            }
        }
    }

    private func metric(_ label: String, value: String) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.title3.bold()).monospacedDigit()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

func quotaFill(_ fraction: Double, tint: Color) -> some View {
    GeometryReader { track in
        ZStack(alignment: .leading) {
            Capsule().fill(Color.secondary.opacity(0.18))
            Capsule().fill(tint)
                .frame(width: track.size.width * min(max(fraction, 0), 1))
        }
    }
    .frame(height: 5)
    .accessibilityHidden(true)
}

private func quotaPeriod(_ cycle: CodexQuotaCycle, language: AppLanguage) -> String {
    let start = Date(timeIntervalSince1970: cycle.start_at)
    let year = Calendar.current.component(.year, from: start)
    let prefix = year == Calendar.current.component(.year, from: .now) ? "" : "\(year) "
    let format = Date.FormatStyle().month(.twoDigits).day(.twoDigits).hour(.twoDigits(amPM: .omitted)).minute(.twoDigits).locale(language.locale)
    return prefix + start.formatted(format) + " → " + Date(timeIntervalSince1970: cycle.end_at).formatted(format)
}

private func quotaTokens(_ tokens: Int?) -> String {
    tokens.map(countText) ?? "—"
}
