import Foundation
import UserNotifications

/// Optional banner when a session waits for approval.
///
/// Off by default. Permission is requested only when the user turns the
/// setting on, never at launch (Apple: ask in context, when the benefit is clear).
enum Notifier {
    private static var available: Bool { Bundle.main.bundleIdentifier != nil }

    static func requestPermission(completion: @escaping @Sendable (Bool) -> Void) {
        guard available else { completion(false); return }
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { ok, _ in
            completion(ok)
        }
    }

    @MainActor
    static func approvalNeeded(project: String, turn: Int) {
        guard available, UserDefaults.standard.bool(forKey: SettingsKeys.notifyOnApproval) else { return }
        let content = UNMutableNotificationContent()
        content.title = project
        content.body = "Turn \(turn) is waiting for your approval."
        content.sound = .default
        let req = UNNotificationRequest(identifier: "approval-\(project)-\(turn)", content: content, trigger: nil)
        UNUserNotificationCenter.current().add(req)
    }
}
