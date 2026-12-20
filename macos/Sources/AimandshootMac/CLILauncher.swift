import Foundation

/// Starts `aimandshoot start --headless` in a project folder.
///
/// Apps launched from the Finder get a minimal PATH, so the CLI is looked up
/// in the path set in Settings, then PATH, then the usual install locations.
/// The app never reads or passes API keys: the CLI loads them from the
/// project's own `.env.aas`, as it does in Terminal.
enum CLILauncher {
    enum LaunchError: LocalizedError {
        case notAProject(String)
        case cliNotFound

        var errorDescription: String? {
            switch self {
            case .notAProject(let name):
                return "“\(name)” isn't an aimandshoot project yet. Run `aimandshoot init --goal …` in that folder first."
            case .cliNotFound:
                return "The aimandshoot command wasn't found. Set its path in Settings."
            }
        }
    }

    static var searchDirectories: [String] {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let path = (ProcessInfo.processInfo.environment["PATH"] ?? "").split(separator: ":").map(String.init)
        return path + ["/opt/homebrew/bin", "/usr/local/bin", "\(home)/.local/bin", "\(home)/.pyenv/shims"]
    }

    static func resolveCLI() -> URL? {
        let fm = FileManager.default
        if let custom = UserDefaults.standard.string(forKey: SettingsKeys.cliPath), !custom.isEmpty {
            let p = (custom as NSString).expandingTildeInPath
            return fm.isExecutableFile(atPath: p) ? URL(fileURLWithPath: p) : nil
        }
        for dir in searchDirectories {
            let p = (dir as NSString).appendingPathComponent("aimandshoot")
            if fm.isExecutableFile(atPath: p) { return URL(fileURLWithPath: p) }
        }
        return nil
    }

    static func startHeadless(in folder: URL) throws {
        let marker = folder.appendingPathComponent("plans/master_plan.md")
        guard FileManager.default.fileExists(atPath: marker.path) else {
            throw LaunchError.notAProject(folder.lastPathComponent)
        }
        guard let cli = resolveCLI() else { throw LaunchError.cliNotFound }

        let p = Process()
        p.executableURL = cli
        p.arguments = ["start", "--headless"]
        p.currentDirectoryURL = folder
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = searchDirectories.joined(separator: ":")
        let runtime = UserDefaults.standard.string(forKey: SettingsKeys.runtimeDirectory) ?? ""
        if !runtime.isEmpty { env["AIMANDSHOOT_RUNTIME_DIR"] = (runtime as NSString).expandingTildeInPath }
        p.environment = env
        // The session is independent of the app: it keeps running if the app
        // quits, and logs to ~/.config/aimandshoot/logs like any other run.
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try p.run()
    }
}
