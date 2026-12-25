import Foundation
import AVFoundation
import CoreGraphics
import AppKit

public struct PermissionStatus: Codable, Sendable {
    public let screenRecording: Bool
    public let microphone: String

    public init(screenRecording: Bool, microphone: String) {
        self.screenRecording = screenRecording
        self.microphone = microphone
    }
}

public enum Permissions {
    public static func currentStatus() -> PermissionStatus {
        let screenOK = CGPreflightScreenCaptureAccess()
        let micStatus: String
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            micStatus = "authorized"
        case .denied:
            micStatus = "denied"
        case .restricted:
            micStatus = "restricted"
        case .notDetermined:
            micStatus = "notDetermined"
        @unknown default:
            micStatus = "unknown"
        }
        return PermissionStatus(screenRecording: screenOK, microphone: micStatus)
    }

    @discardableResult
    public static func requestScreenRecording() -> Bool {
        return CGRequestScreenCaptureAccess()
    }

    public static func requestMicrophone() async -> Bool {
        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        switch status {
        case .authorized:
            return true
        case .notDetermined:
            return await withCheckedContinuation { continuation in
                AVCaptureDevice.requestAccess(for: .audio) { granted in
                    continuation.resume(returning: granted)
                }
            }
        default:
            return false
        }
    }

    public static func openScreenRecordingSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") {
            NSWorkspace.shared.open(url)
        }
    }

    public static func openMicrophoneSettings() {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
            NSWorkspace.shared.open(url)
        }
    }
}
