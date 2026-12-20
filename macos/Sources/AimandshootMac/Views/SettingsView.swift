import AimandshootLink
import SwiftUI

struct SettingsView: View {
    @Environment(AppModel.self) private var model
    @AppStorage(SettingsKeys.cliPath) private var cliPath = ""
    @AppStorage(SettingsKeys.runtimeDirectory) private var runtimeDirectory = ""
    @AppStorage(SettingsKeys.notifyOnApproval) private var notify = false
    @State private var notifyDenied = false

    var body: some View {
        Form {
            Section {
                TextField("Path", text: $cliPath, prompt: Text("Find automatically"))
                if let found = CLILauncher.resolveCLI() {
                    LabeledContent("Using", value: found.path)
                        .font(.caption)
                } else {
                    Text("Not found. Install with `pip install aimandshoot` or set the path.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            } header: {
                Text("Command-Line Tool")
            } footer: {
                Text("Used only for File ▸ New Session. Sessions you start in Terminal appear on their own.")
            }

            Section {
                TextField("Folder", text: $runtimeDirectory, prompt: Text(Registry.runtimeDirectory().path))
                    .onSubmit { model.restartWatcher() }
            } header: {
                Text("Sessions Folder")
            } footer: {
                Text("Where running sessions announce themselves. Leave empty unless you set AIMANDSHOOT_RUNTIME_DIR for the CLI.")
            }

            Section("Notifications") {
                Toggle("Notify me when a turn needs approval", isOn: $notify)
                    .onChange(of: notify) { _, on in
                        guard on else { return }
                        Notifier.requestPermission { granted in
                            Task { @MainActor in
                                if !granted { notify = false; notifyDenied = true }
                            }
                        }
                    }
                if notifyDenied {
                    Text("Notifications are turned off for aimandshoot in System Settings ▸ Notifications.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }

            Section("Privacy") {
                Text("aimandshoot for Mac talks only to aimandshoot sessions on this Mac, over local sockets that only your user account can open. It makes no network connections, collects no data, and never reads your API keys.")
                    .font(.callout)
                    .foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .frame(width: 520)
        .onDisappear { model.restartWatcher() }
    }
}
