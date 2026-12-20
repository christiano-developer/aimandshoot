import Darwin
import Foundation

/// Finds running CLI sessions. Mirrors `link/paths.py` and `link/registry.py`.
public enum Registry {
    /// `$AIMANDSHOOT_RUNTIME_DIR`, a path set in Settings, or the default
    /// `~/Library/Application Support/aimandshoot/link`.
    ///
    /// The app is not sandboxed: a sandboxed app's Library is redirected into
    /// its own container, where it would never see the CLI's sessions.
    public static func runtimeDirectory(override: String? = nil) -> URL {
        if let o = override?.trimmingCharacters(in: .whitespaces), !o.isEmpty {
            return URL(fileURLWithPath: (o as NSString).expandingTildeInPath, isDirectory: true)
        }
        if let env = ProcessInfo.processInfo.environment["AIMANDSHOOT_RUNTIME_DIR"], !env.isEmpty {
            return URL(fileURLWithPath: (env as NSString).expandingTildeInPath, isDirectory: true)
        }
        let home = FileManager.default.homeDirectoryForCurrentUser
        return home
            .appendingPathComponent("Library/Application Support/aimandshoot/link", isDirectory: true)
    }

    public static func sessionsDirectory(override: String? = nil) -> URL {
        runtimeDirectory(override: override).appendingPathComponent("sessions", isDirectory: true)
    }

    /// Live sessions, newest first. Entries that aren't ours, are readable by
    /// others, or whose process is gone are skipped (the CLI deletes stale ones).
    public static func list(in dir: URL) -> [SessionEntry] {
        guard isPrivateDirectory(dir.path),
              let names = try? FileManager.default.contentsOfDirectory(atPath: dir.path)
        else { return [] }
        var out: [SessionEntry] = []
        for name in names where name.hasSuffix(".json") && !name.hasPrefix(".") {
            let path = dir.appendingPathComponent(name).path
            guard isPrivateFile(path),
                  let data = FileManager.default.contents(atPath: path),
                  let entry = try? JSONDecoder().decode(SessionEntry.self, from: data),
                  entry.protocolVersion == linkProtocolVersion,
                  processIsAlive(entry.pid)
            else { continue }
            out.append(entry)
        }
        return out.sorted { $0.startedAt > $1.startedAt }
    }

    static func processIsAlive(_ pid: Int32) -> Bool {
        kill(pid, 0) == 0 || errno == EPERM
    }

    static func isPrivateFile(_ path: String) -> Bool {
        var st = stat()
        guard lstat(path, &st) == 0 else { return false }
        return (st.st_mode & mode_t(S_IFMT)) == mode_t(S_IFREG) && st.st_uid == getuid() && (st.st_mode & 0o077) == 0
    }

    static func isPrivateDirectory(_ path: String) -> Bool {
        var st = stat()
        guard lstat(path, &st) == 0 else { return false }
        return (st.st_mode & mode_t(S_IFMT)) == mode_t(S_IFDIR) && st.st_uid == getuid() && (st.st_mode & 0o077) == 0
    }
}

/// Calls back when the sessions directory changes (a session starts, stops,
/// or changes state), plus a slow timer to catch processes that died without
/// cleaning up.
public final class RegistryWatcher: @unchecked Sendable {
    private let dir: URL
    private let onChange: @Sendable () -> Void
    private var source: DispatchSourceFileSystemObject?
    private var timer: DispatchSourceTimer?
    private let queue = DispatchQueue(label: "aimandshoot.registry")

    public init(dir: URL, onChange: @escaping @Sendable () -> Void) {
        self.dir = dir
        self.onChange = onChange
    }

    public func start() {
        queue.async { [self] in
            attach()
            let t = DispatchSource.makeTimerSource(queue: queue)
            t.schedule(deadline: .now() + 3, repeating: 3)
            t.setEventHandler { [weak self] in
                guard let self else { return }
                if self.source == nil { self.attach() }  // dir appeared later
                self.onChange()
            }
            t.resume()
            timer = t
        }
    }

    private func attach() {
        let fd = open(dir.path, O_EVTONLY)
        guard fd >= 0 else { return }
        let s = DispatchSource.makeFileSystemObjectSource(
            fileDescriptor: fd, eventMask: [.write, .rename, .delete], queue: queue)
        s.setEventHandler { [weak self] in
            guard let self else { return }
            if s.data.contains(.delete) || s.data.contains(.rename) {
                s.cancel()
                self.source = nil
            }
            self.onChange()
        }
        s.setCancelHandler { close(fd) }
        s.resume()
        source = s
    }

    public func stop() {
        queue.async { [self] in
            source?.cancel()
            source = nil
            timer?.cancel()
            timer = nil
        }
    }
}
