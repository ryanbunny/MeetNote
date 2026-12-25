// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MeetRecorder",
    platforms: [
        .macOS(.v15)
    ],
    products: [
        .library(name: "MeetCaptureCore", targets: ["MeetCaptureCore"]),
        .executable(name: "MeetNoteBar", targets: ["MeetNoteBar"])
    ],
    targets: [
        .target(
            name: "MeetCaptureCore",
            linkerSettings: [
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("CoreMedia"),
                .linkedFramework("CoreVideo"),
                .linkedFramework("VideoToolbox"),
                .linkedFramework("CoreGraphics"),
                .linkedFramework("CoreAudio"),
                .linkedFramework("AudioToolbox"),
                .linkedFramework("Accelerate"),
                .linkedFramework("AppKit")
            ]
        ),
        .executableTarget(
            name: "MeetNoteBar",
            dependencies: ["MeetCaptureCore"],
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("SwiftUI"),
                .linkedFramework("UserNotifications"),
                .linkedFramework("ServiceManagement"),
                .linkedFramework("CoreAudio"),
                .linkedFramework("Network")
            ]
        )
    ],
    swiftLanguageModes: [.v5]
)
