import Charts
import SwiftUI

struct ParetoPoint: Identifiable {
    let id: String
    let model: String
    let metrics: Metrics
    let rate, delay: Double

    init?(name: String, model: String, metrics: Metrics, speed: UsageMetric) {
        guard let rate = speed.value(metrics), rate.isFinite, rate >= 0,
              let delay = metrics.ttft, delay.isFinite, delay >= 0 else { return nil }
        id = name
        self.model = model
        self.metrics = metrics
        self.rate = rate
        self.delay = delay
    }

    static func frontier(_ points: [Self]) -> [Self] {
        points.filter { point in
            !points.contains {
                $0.rate >= point.rate && $0.delay <= point.delay &&
                ($0.rate > point.rate || $0.delay < point.delay)
            }
        }
    }
}

struct ParetoChart: View {
    @AppStorage("language") private var language = AppLanguage.chinese
    let groups: [String: (model: String, metrics: Metrics)]
    let speed: UsageMetric
    @Environment(\.colorScheme) private var scheme
    @State private var hovered: String?

    private var palette: InstrumentPalette { InstrumentPalette(dark: scheme == .dark) }
    private static let symbols = ["circle.fill", "diamond.fill", "triangle.fill", "square.fill", "plus",
                                  "star.fill", "hexagon.fill", "xmark", "pentagon.fill", "seal.fill",
                                  "octagon.fill", "suit.club.fill", "heart.fill"]
    private static let hues = [0.58, 0.075, 0.77, 0.495, 0.96, 0.66, 0.12]

    private func color(_ index: Int) -> Color {
        Color(hue: Self.hues[index % Self.hues.count], saturation: palette.dark ? 0.48 : 0.67,
              brightness: palette.dark ? 0.92 : 0.68)
    }

    var body: some View {
        let points = groups.compactMap { name, group in
            ParetoPoint(name: name, model: group.model, metrics: group.metrics, speed: speed)
        }.sorted { ($0.rate, $0.delay, $0.id) < ($1.rate, $1.delay, $1.id) }
        let front = ParetoPoint.frontier(points)
        let models = Set(groups.values.map(\.model)).sorted()
        let visible = Set(points.map(\.model))
        let minimum = points.first?.rate ?? 0
        let maximum = points.last?.rate ?? 0
        let padding = max(1, maximum * (minimum == maximum ? 0.2 : 0.04))
        let low = points.map(\.delay).min() ?? 0
        let high = points.map(\.delay).max() ?? 0
        let logScale = low > 0 && high >= 10 * low
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Text(logScale ? language.text("TTFT (s) · 对数刻度") : "TTFT (s)")
                Spacer()
                if points.count < groups.count {
                    Text(language.text("缺少计时的组合数 %@", (groups.count - points.count).formatted())).foregroundStyle(palette.muted)
                }
                if !points.isEmpty {
                    HStack(spacing: 6) {
                        Rectangle().frame(width: 28, height: 2)
                            .overlay(Circle().fill(palette.surface).frame(width: 9, height: 9)
                                .overlay(Circle().strokeBorder(palette.accent, lineWidth: 2)))
                        Text(language.text("帕累托前沿 · %@ 组", front.count.formatted()))
                    }
                    .foregroundStyle(palette.accent)
                    .help(language.text("越靠右速度越高，越靠下首字延迟越低。绿圈表示无法在不牺牲一项的同时改善另一项。"))
                }
            }
            if points.isEmpty {
                Text(language.text("没有同时具备首字延迟和所选速率的组合"))
                    .frame(maxWidth: .infinity, minHeight: 70).foregroundStyle(palette.muted)
            } else {
                plot(points, front: front, models: models)
                    .chartXScale(domain: max(0, minimum - padding)...(maximum + padding),
                                 range: .plotDimension(padding: 12))
                    .chartXAxis { AxisMarks(values: .automatic(desiredCount: 7)) }
                    .chartYScale(domain: (logScale ? low : 0)...(high > 0 ? high : 1),
                                 range: .plotDimension(padding: 14), type: logScale ? .log : .linear)
                    .chartYAxis {
                        if logScale {
                            AxisMarks(position: .leading, values: logTicks(low, high))
                        } else {
                            AxisMarks(position: .leading, values: .automatic(desiredCount: 6))
                        }
                    }
                    .frame(height: 245)
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 120), alignment: .leading)], spacing: 6) {
                    ForEach(models.filter(visible.contains), id: \.self) { model in
                        HStack(spacing: 6) {
                            symbol(models.firstIndex(of: model) ?? 0)
                            Text(model).lineLimit(1).truncationMode(.middle).help(model)
                        }
                    }
                }
            }
        }
        .font(InstrumentType.face(12))
        .onChange(of: speed) { _ in hovered = nil }
    }

    private func logTicks(_ low: Double, _ high: Double) -> [Double] {
        var unit = pow(10, floor(log10(low)))
        var ticks = [Double]()
        while unit <= high {
            for factor in high / low > 1000 ? [1.0] : [1.0, 2.0, 5.0] {
                let tick = unit * factor
                if (low...high).contains(tick) { ticks.append(tick) }
            }
            unit *= 10
        }
        return ticks
    }

    private func symbol(_ index: Int) -> some View {
        let name = index < Self.symbols.count ? Self.symbols[index] : "\(index + 1).circle.fill"
        return Image(systemName: name).font(.system(size: 11, weight: .bold))
            .foregroundStyle(color(index)).frame(width: 14, height: 14)
    }

    private func plot(_ points: [ParetoPoint], front: [ParetoPoint], models: [String]) -> some View {
        let frontIDs = Set(front.map(\.id))
        return Chart {
            ForEach(points) { point in
                LineMark(x: .value(language.text("速度"), point.rate), y: .value("TTFT", point.delay),
                         series: .value(language.text("模型"), point.model))
                    .lineStyle(StrokeStyle(lineWidth: 1.2, dash: [4, 4]))
                    .foregroundStyle(color(models.firstIndex(of: point.model) ?? 0).opacity(0.65))
                    .accessibilityHidden(true)
            }
            ForEach(front) { point in
                LineMark(x: .value(language.text("速度"), point.rate), y: .value("TTFT", point.delay),
                         series: .value(language.text("模型"), language.text("帕累托前沿")))
                    .lineStyle(StrokeStyle(lineWidth: 2, lineJoin: .round))
                    .foregroundStyle(palette.accent)
                    .accessibilityHidden(true)
            }
            ForEach(points) { point in
                let optimal = frontIDs.contains(point.id)
                PointMark(x: .value(language.text("速度"), point.rate), y: .value("TTFT", point.delay))
                    .symbol {
                        symbol(models.firstIndex(of: point.model) ?? 0)
                            .padding(optimal ? 3 : 1)
                            .background(Circle().fill(palette.surface))
                            .overlay(Circle().strokeBorder(palette.accent, lineWidth: optimal ? 1.8 : 0))
                            .scaleEffect(hovered == point.id ? 1.25 : 1)
                    }
                    .accessibilityLabel(point.id + (optimal ? language.text("，帕累托前沿") : ""))
                    .accessibilityValue(detail(point))
            }
        }
        .chartLegend(.hidden)
        .chartXAxisLabel(language.text(speed.rawValue), position: .bottom, alignment: .center)
        .chartOverlay { proxy in
            GeometryReader { frame in
                let area = frame[proxy.plotAreaFrame]
                Color.clear.contentShape(Rectangle()).onContinuousHover { phase in
                    guard case let .active(location) = phase else { hovered = nil; return }
                    var nearest: String?
                    var distance: CGFloat = 15
                    for point in points {
                        guard let p = proxy.position(for: (x: point.rate, y: point.delay)) else { continue }
                        let d = hypot(p.x + area.minX - location.x, p.y + area.minY - location.y)
                        if d < distance { distance = d; nearest = point.id }
                    }
                    if hovered != nearest { hovered = nearest }
                }
                if let focus = points.first(where: { $0.id == hovered }),
                   let p = proxy.position(for: (x: focus.rate, y: focus.delay)) {
                    let x = p.x + area.minX
                    let right = x < frame.size.width / 2
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(points.filter { $0.rate == focus.rate && $0.delay == focus.delay }) { point in
                            Text(point.id).foregroundStyle(frontIDs.contains(point.id) ? palette.accent : palette.ink)
                                .font(InstrumentType.face(14))
                            Text(detail(point)).lineSpacing(3)
                        }
                    }
                    .fixedSize().padding(11)
                    .background(RoundedRectangle(cornerRadius: 7).fill(palette.surface).shadow(radius: 4, y: 1))
                    .overlay(RoundedRectangle(cornerRadius: 7).stroke(palette.rule))
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: right ? .leading : .trailing)
                    .offset(x: right ? x + 16 : x - frame.size.width - 16,
                            y: min(35, max(-55, p.y + area.minY - frame.size.height / 2)))
                    .allowsHitTesting(false)
                }
            }
        }
    }

    private func detail(_ point: ParetoPoint) -> String {
        let m = point.metrics
        let timing = speed == .generation ? m.generation : m.elapsed
        let rate = speed == .generation ? language.text("输出") : language.text("含等待")
        return [
            language.text("%@ %@ t/s（%@ 次） · TTFT %@（%@ 回合）", rate, timing.display, timing.n.formatted(),
                          m.ttftDisplay, m.ttftCount.formatted()),
            language.text("输入 %@ · 输出 %@ Token", m.requests > 0 ? m.input.formatted() : "—",
                          m.requests > 0 ? m.output.formatted() : "—"),
            language.text("缓存读 %@ · 命中率 %@", m.cacheSamples > 0 ? m.read.formatted() : "—", m.hit),
            language.text("合计 %@ · 推理 %@ Token", m.tokens.formatted(),
                          m.reasoningSamples > 0 ? m.reasoning.formatted() : "—")
        ].joined(separator: "\n")
    }
}
