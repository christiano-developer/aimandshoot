import AimandshootLink
import Foundation
import Observation

/// App-wide state: the live sessions found in the registry, and one
/// `SessionModel` (one connection) per session the user has opened.
@MainActor
@Observable
final class AppModel {
    private(set) var sessions: [SessionEntry] = []
    var selection: String?
    var showNewSession = false
    var launchError: String?

    private var models: [String: SessionModel] = [:]
    private var watcher: RegistryWatcher?
    private var watchedDir: URL?

    init() {
        restartWatcher()
    }

    var runtimeOverride: String {
        UserDefaults.standard.string(forKey: SettingsKeys.runtimeDirectory) ?? ""
    }

    var sessionsDirectory: URL { Registry.sessionsDirectory(override: runtimeOverride) }

    func restartWatcher() {
        watcher?.stop()
        let dir = sessionsDirectory
        watchedDir = dir
        let w = RegistryWatcher(dir: dir) { [weak self] in
            Task { @MainActor in self?.refresh() }
        }
        w.start()
        watcher = w
        refresh()
    }

    func refresh() {
        let found = Registry.list(in: sessionsDirectory)
        if found != sessions { sessions = found }
        // Tell open sessions whose process went away.
        let live = Set(found.map(\.id))
        for (id, m) in models where !live.contains(id) {
            m.processGone()
        }
    }

    /// Create (and attach) the model for a session on first use. Called from
    /// `.onChange`/`.task`, never from a view body.
    func open(_ id: String) {
        guard models[id] == nil, let entry = sessions.first(where: { $0.id == id }) else { return }
        let m = SessionModel(entry: entry)
        models[id] = m
        m.attach()
    }

    func model(for id: String) -> SessionModel? { models[id] }

    var selectedSession: SessionModel? {
        guard let id = selection else { return nil }
        return models[id]
    }

    func entry(for id: String) -> SessionEntry? {
        sessions.first { $0.id == id }
    }

    func detach(_ id: String) {
        models[id]?.detach()
        models[id] = nil
    }

    // MARK: Launching

    func launchSession(in folder: URL) {
        launchError = nil
        do {
            try CLILauncher.startHeadless(in: folder)
            // Select it as soon as it announces itself.
            let root = folder.standardizedFileURL.resolvingSymlinksInPath().path
            Task { @MainActor in
                for _ in 0..<40 {
                    try? await Task.sleep(nanoseconds: 250_000_000)
                    refresh()
                    if let e = sessions.first(where: { $0.projectRoot == root }) {
                        selection = e.id
                        return
                    }
                }
                launchError = "The session didn't start. Check that the folder is an aimandshoot project and that the CLI path in Settings is right."
            }
        } catch {
            launchError = error.localizedDescription
        }
    }
}

enum SettingsKeys {
    static let runtimeDirectory = "runtimeDirectory"
    static let cliPath = "cliPath"
    static let notifyOnApproval = "notifyOnApproval"
}
