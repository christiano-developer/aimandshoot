// swift-tools-version: 5.10
// The aimandshoot Mac app. Open this folder in Xcode, or build from Terminal
// with `swift build` / `scripts/make-app.sh` (see README.md).
import PackageDescription

let package = Package(
    name: "AimandshootMac",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "aimandshoot-mac", targets: ["AimandshootMac"]),
        .library(name: "AimandshootLink", targets: ["AimandshootLink"]),
    ],
    targets: [
        // Protocol, socket client and session registry: no UI, unit-tested.
        .target(name: "AimandshootLink"),
        // The SwiftUI app.
        .executableTarget(
            name: "AimandshootMac",
            dependencies: ["AimandshootLink"]
        ),
        .testTarget(
            name: "AimandshootLinkTests",
            dependencies: ["AimandshootLink"]
        ),
    ],
    swiftLanguageVersions: [.v5]
)
