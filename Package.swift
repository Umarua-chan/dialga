// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "Dialga",
    defaultLocalization: "zh-Hans",
    platforms: [.macOS(.v13)],
    targets: [
        .executableTarget(name: "Dialga", resources: [.process("Resources")]),
        .testTarget(name: "DialgaTests", dependencies: ["Dialga"])
    ]
)
