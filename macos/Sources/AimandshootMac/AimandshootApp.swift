import AimandshootLink
import SwiftUI

@main
struct AimandshootApp: App {
    // View state is stored as plain `State` values, not with the `@State`
    // attribute: in newer SDKs `@State` is a macro whose plugin ships only with
    // Xcode, so the attribute breaks builds that use Command Line Tools alone.
    private let modelState = State(wrappedValue: AppModel())
    private var model: AppModel { modelState.wrappedValue }

    var body: some Scene {
        WindowGroup("aimandshoot", id: "main") {
            ContentView()
                .environment(model)
                .frame(minWidth: 820, minHeight: 520)
        }
        .commands {
            SessionCommands(model: model)
        }

        // A session in a window of its own (File ▸ Open in New Window, or
        // double-click in the sidebar). Several windows can show one session;
        // they share a single connection.
        WindowGroup("Session", for: String.self) { $sessionID in
            if let sessionID {
                SessionWindow(sessionID: sessionID)
                    .environment(model)
                    .frame(minWidth: 640, minHeight: 440)
            }
        }

        Settings {
            SettingsView()
                .environment(model)
        }
    }
}

@MainActor
struct SessionCommands: Commands {
    let model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some Commands {
        CommandGroup(after: .newItem) {
            Button("New Session…") { model.showNewSession = true }
                .keyboardShortcut("n", modifiers: [.command, .shift])
            Button("Open Session in New Window") {
                if let id = model.selection { openWindow(value: id) }
            }
            .keyboardShortcut("o", modifiers: [.command, .shift])
            .disabled(model.selection == nil)
        }
        CommandMenu("Session") {
            Button("Approve Turn") { model.selectedSession?.decide(.approve, note: nil) }
                .keyboardShortcut(.return, modifiers: .command)
                .disabled(model.selectedSession?.pending == nil)
            Button("Pause") { model.selectedSession?.pause() }
                .keyboardShortcut("p", modifiers: [.command, .option])
                .disabled(model.selectedSession?.isAttached != true)
            Divider()
            Button("Refresh Sessions") { model.refresh() }
                .keyboardShortcut("r", modifiers: .command)
        }
    }
}
