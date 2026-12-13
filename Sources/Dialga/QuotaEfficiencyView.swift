import Charts
import SwiftUI

private extension QuotaTotals {
    var pointText: String { points.formatted(.number.precision(.fractionLength(0...2))) }

    func rateText(_ weighted: Bool) -> String {
        quotaRateText(rate(weighted: weighted))
    }

    func weighting(_ language: AppLanguage) -> String {
        guard let weights, weightedRate != nil else { return language.text("用量记录不完整或加权结果超出范围") }
        return language.text("未缓存输入 × %@ + 缓存读取 × %@ + 输出 × %@",
                             QuotaWeights.text(weights.input), QuotaWeights.text(weights.cached), QuotaWeights.text(weights.output))
    }

    func detail(_ language: AppLanguage, basis: String) -> String {
        basis + "\n" +
        language.text("%@ Token ÷ %@ 个百分点\n输入 %@ · 输出 %@\n缓存读取 %@ / %@ 已知输入 · 命中率 %@\n每 1%% 原始 %@ · 加权 %@\n%@",
                      tokens.formatted(), pointText, input.formatted(), (tokens - input).formatted(),
                      read.formatted(), cacheInput.formatted(), hit, rateText(false), rateText(true), weighting(language))
    }
}

struct QuotaEfficiencyView: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let title: String
    let unit: WeeklyUnit
    let samples: [QuotaSample]
    let weights: [String: QuotaWeights]
    @State private var selection: String?
    @State private var weighted = true
    @State private var showingCalculation = false

    var body: some View {
        let groups = QuotaEfficiency.breakdown(samples, weights: weights, weighted: weighted)
        let selected = groups.first { $0.model == selection } ?? groups.max {
            ($0.days.count, $0.total.points) < ($1.days.count, $1.total.points)
        }
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(language.text("额度效率") + " · " + title).font(.headline)
                if let selected {
                    Text(selected.model).foregroundColor(.accentColor)
                }
                Spacer()
                if selected != nil {
                    Picker(language.text("每日趋势"), selection: $weighted) {
                        Text(language.text("原始 Token")).tag(false)
                        Text(language.text("加权 Token")).tag(true)
                    }.labelsHidden().pickerStyle(.segmented).fixedSize()
                }
            }
            if case .native = unit {
                Text(language.text("周倍率未核实，按本档位单独统计。")).font(.caption).foregroundStyle(.secondary)
            }
            if let selected {
                let maximum = groups.compactMap(\.total.weightedRate).max() ?? 0
                if weighted && selected.days.allSatisfy({ $0.value.weightedRate == nil }) {
                    Text(selected.total.weighting(language) + language.text("，可切换到原始 Token。"))
                        .foregroundStyle(.secondary).frame(maxWidth: .infinity, minHeight: 120)
                } else {
                    QuotaDailyChart(item: selected, weighted: weighted, basis: title).id(selected.model)
                }
                VStack(spacing: 2) {
                    columns(nil, maximum: maximum).foregroundStyle(.secondary)
                    Divider()
                    ForEach(groups, id: \.model) { item in
                        let active = selected.model == item.model
                        Button { selection = item.model } label: {
                            columns(item, maximum: maximum)
                                .background(Color.accentColor.opacity(active ? 0.14 : 0),
                                            in: RoundedRectangle(cornerRadius: 5))
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityAddTraits(active ? .isSelected : [])
                        .help(item.total.detail(language, basis: title))
                        .accessibilityValue(item.total.detail(language, basis: title))
                    }
                }.font(InstrumentType.face(13))
            } else {
                Text(language.text("缺少可归到同一模型的连续周额度读数。"))
                    .foregroundStyle(.secondary).padding(.vertical, 10)
            }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    private func columns(_ item: QuotaEfficiency?, maximum: Double) -> some View {
        HStack(spacing: 10) {
            Text(item?.model ?? language.text("模型")).frame(minWidth: 120, maxWidth: .infinity, alignment: .leading)
            Text(item?.total.rateText(false) ?? (weighted ? language.text("原始 / 1%") : language.text("原始 / 1% ↓")))
                .frame(width: 106, alignment: .trailing)
            HStack(spacing: 8) {
                Text(item?.total.rateText(true) ?? (weighted ? language.text("加权 / 1% ↓") : language.text("加权 / 1%")))
                    .frame(width: 106, alignment: .trailing)
                    .foregroundColor(item?.total.weightedRate == nil ? .secondary : .accentColor)
                if item == nil {
                    Button { showingCalculation.toggle() } label: {
                        Image(systemName: "exclamationmark.circle")
                            .font(.system(size: 14)).frame(width: 20, height: 18)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(language.text("加权 Token 计算方法"))
                    .help(language.text("查看加权 Token 计算方法"))
                    .popover(isPresented: $showingCalculation) { calculation }
                } else if let rate = item?.total.weightedRate, maximum > 0 {
                    quotaFill(rate / maximum, tint: .accentColor)
                }
            }.frame(minWidth: 130, maxWidth: .infinity, alignment: .leading)
            Text(item?.total.hit ?? language.text("命中率")).frame(width: 57, alignment: .trailing)
            Text(item?.total.pointText ?? language.text("消耗百分点")).frame(width: 82, alignment: .trailing)
                .help(title + " · " + language.text("各有效区间消耗的百分点之和，跨周期可超过 100%。"))
            Text(item.map { String($0.days.count) } ?? language.text("天数")).frame(width: 36, alignment: .trailing)
        }
        .padding(.horizontal, 8).padding(.vertical, 5).lineLimit(1)
    }

    private var calculation: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(title).font(.headline)
            WeightFormula(language: language)
            if case .plus = unit {
                Text(language.text("每段已用百分点增量乘以该段的套餐周倍率，再求和。Plus 的周倍率为 1。"))
            } else {
                Text(language.text("周倍率未核实，按本档位的官方已用百分点增量求和。"))
            }
            Text(language.text("输出包含推理 Token。标准档和 Fast 共用「设置 → 高级 → 加权 Token → 模型权重」中的权重。"))
            Text(language.text("跨设备用量和读数取整会影响比值，不能据此推算套餐上限。"))
                .font(.caption).foregroundStyle(.secondary)
        }
        .font(InstrumentType.face(13)).foregroundStyle(.primary)
        .lineLimit(nil).lineSpacing(2)
        .frame(width: 340, alignment: .leading).fixedSize(horizontal: false, vertical: true)
        .padding(16)
    }
}

private struct QuotaDailyChart: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let item: QuotaEfficiency
    let weighted: Bool
    let basis: String
    @State private var hover: String?
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let days = item.days
        let dates = days.map { $0.key.formatted(.dateTime.year().month(.twoDigits).day(.twoDigits).locale(language.locale)) }
        let focus = hover.flatMap { dates.firstIndex(of: $0) } ?? (days.count - 1)
        let value = days[focus].value
        let metric = weighted ? language.text("加权 Token / 1%") : language.text("Token / 1%")
        let unit = basis + " · " + metric
        VStack(spacing: 6) {
            HStack(spacing: 14) {
                Text(dates[focus])
                Text(basis + " · " + value.rateText(weighted) + " " + metric).foregroundColor(.accentColor)
                Spacer()
                if weighted && value.weightedRate == nil {
                    Text(value.weighting(language))
                } else {
                    Text(language.text("消耗 %@ 个百分点", value.pointText))
                    Text(language.text("命中率 ") + value.hit)
                    Text(language.text("输出 ") + countText(value.tokens - value.input))
                }
            }.font(InstrumentType.face(13)).foregroundStyle(.secondary)
            Chart {
                ForEach(days.indices, id: \.self) { index in
                    if let rate = days[index].value.rate(weighted: weighted) {
                        BarMark(x: .value(language.text("日期"), dates[index]), y: .value(unit, rate),
                                width: .fixed(min(44, 430 / CGFloat(days.count))))
                        .foregroundStyle(Color.accentColor.opacity(focus == index ? 1 : 0.62))
                        .cornerRadius(3)
                        .annotation(position: .top, spacing: 2) {
                            if days.count <= 7 {
                                Text(days[index].value.rateText(weighted)).font(InstrumentType.face(11))
                                    .padding(.horizontal, 3)
                                    .background(InstrumentPalette(dark: scheme == .dark).surface)
                            }
                        }
                        .accessibilityValue(days[index].value.detail(language, basis: basis))
                    }
                }
                if days.count > 1, let rate = item.total.rate(weighted: weighted) {
                    RuleMark(y: .value(language.text("整体 ") + unit, rate))
                        .foregroundStyle(Color.secondary)
                        .lineStyle(StrokeStyle(lineWidth: 1, dash: [4, 4]))
                }
            }
            .chartXScale(domain: dates)
            .chartYAxis {
                AxisMarks(position: .leading, values: .automatic(desiredCount: 4)) { tick in
                    AxisGridLine()
                    AxisValueLabel {
                        if let number = tick.as(Double.self) {
                            Text(number.formatted(.number.notation(.compactName).locale(Locale(identifier: "en_US"))))
                        }
                    }
                }
            }
            .chartXAxis {
                AxisMarks(values: dates) { tick in
                    AxisValueLabel {
                        if let label = tick.as(String.self), let index = dates.firstIndex(of: label) {
                            Text(days[index].key.formatted(.dateTime.month(.twoDigits).day(.twoDigits).locale(language.locale)))
                        }
                    }
                }
            }
            .chartOverlay { proxy in
                GeometryReader { frame in
                    Color.clear.contentShape(Rectangle()).onContinuousHover { phase in
                        if case let .active(location) = phase {
                            hover = proxy.value(atX: location.x - frame[proxy.plotAreaFrame].minX, as: String.self)
                        } else { hover = nil }
                    }
                }
            }
            .frame(height: 120)
            .help(value.detail(language, basis: basis) + (days.count > 1 && item.total.rate(weighted: weighted) != nil ? language.text("\n虚线为所选模型的整体比值") : ""))
        }
    }
}
