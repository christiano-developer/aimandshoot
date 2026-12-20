import AimandshootLink
import Foundation
import Observation

struct LogLine: Identifiable, Hashable {
    enum Kind { case log, event, warning, error, success }
    let id: Int
    let text: String
    let kind: Kind
    let date: Date
}

/// One attached CLI session, shared by every window that shows it.
@MainActor
@Observable
final class SessionModel {
    enum Connection: Equatable {
        case connecting
        case attached
        case disconnected(String)
    }

    let entry: SessionEntry
    private(set) var connection: Connection = .connecting
    private(set) var state: String
    private(set) var status: SessionStatus?
    private(set) var plan: SessionPlan?
    private(set) var pending: ApprovalRequest?
    private(set) var lines: [LogLine] = []
    private(set) var otherClients = 0
    private(set) var pauseQueued = false
    var lastError: String?
    var busy = false
    /// Draft note for the pending decision; cleared for every new turn.
    var decisionNote = ""

    private var client: SessionClient?
    private var pump: Task<Void, Never>?
    private var lineID = 0
    private static let maxLines = 5_000

    init(entry: SessionEntry) {
        self.entry = entry
        self.state = entry.state
    }

    var isAttached: Bool { connection == .attached }

    // MARK: Connection

    func attach() {
        guard client == nil else { return }
        connection = .connecting
        let c = SessionClient(entry: entry, clientName: "aimandshoot for Mac")
        client = c
        Task {
            do {
                let hello = try await c.connect()
                load(hello)
                connection = .attached
                pump = Task { [weak self] in
                    for await ev in c.events {
                        self?.handle(ev)
                    }
                    self?.connectionLost()
                }
            } catch {
                client = nil
                connection = .disconnected(error.localizedDescription)
            }
        }
    }

    func detach() {
        pump?.cancel()
        client?.close()
        client = nil
        connection = .disconnected("Detached")
    }

    func reconnect() {
        detach()
        attach()
    }

    func processGone() {
        if case .disconnected = connection { return }
        detach()
        connection = .disconnected("The session has stopped.")
        state = "ended"
    }

    private func connectionLost() {
        if case .disconnected = connection { return }
        client = nil
        connection = .disconnected("Connection closed.")
    }

    private func load(_ hello: HelloResult) {
        lines.removeAll()
        state = hello.state ?? state
        status = hello.status
        plan = hello.plan
        pending = hello.pendingApproval
        otherClients = max(0, hello.clients - 1)
        for ev in hello.recentLogs { handle(ev) }
    }

    // MARK: Events

    private func handle(_ ev: LinkEvent) {
        let d = ev.data
        switch ev.name {
        case "log":
            let sev = d["severity"]?.stringValue ?? "info"
            let kind: LogLine.Kind = sev == "red" ? .error : sev == "yellow" ? .warning : sev == "green" ? .success : .log
            append(d["text"]?.stringValue ?? "", kind)
        case "status":
            status = try? d.decode(SessionStatus.self)
        case "plan":
            plan = try? d.decode(SessionPlan.self)
        case "state":
            state = d["state"]?.stringValue ?? state
        case "approval.requested":
            guard let req = try? d.decode(ApprovalRequest.self) else { return }
            if req.auto == true {
                append("Turn \(req.turn) auto-approved", .event)
            } else {
                if pending?.approvalID != req.approvalID { decisionNote = "" }
                pending = req
                append(req.kind == "plan_update" ? "Plan update waiting for approval" : "Turn \(req.turn) waiting for approval", .event)
                Notifier.approvalNeeded(project: entry.projectName, turn: req.turn)
            }
        case "approval.resolved":
            if pending?.approvalID == d["approval_id"]?.stringValue {
                pending = nil
                decisionNote = ""
            }
            let decision = d["decision"]?.stringValue ?? "?"
            if decision == "pause" { pauseQueued = false }
            var text = "\(decision.capitalized) by \(d["by"]?.stringValue ?? "?")"
            if let note = d["note"]?.stringValue { text += " — \(note)" }
            append(text, decision == "approve" ? .success : .event)
        case "pause.requested":
            pauseQueued = true
            append("Pause requested by \(d["by"]?.stringValue ?? "?"); it applies at the next decision", .event)
        case "steer":
            append("\(d["by"]?.stringValue ?? "?") added a \(d["kind"]?.stringValue ?? "note"): \(d["text"]?.stringValue ?? "")", .event)
        case "client.attached", "client.detached":
            otherClients = max(0, (d["clients"]?.intValue ?? 1) - 1)
        case "session.ended":
            state = "ended"
            pending = nil
            append(d["message"]?.stringValue ?? "Session ended", .event)
        default:
            break  // newer CLI, newer event: ignore (protocol rule)
        }
    }

    private func append(_ text: String, _ kind: LogLine.Kind) {
        guard !text.isEmpty else { return }
        lineID += 1
        lines.append(LogLine(id: lineID, text: text, kind: kind, date: .now))
        if lines.count > Self.maxLines { lines.removeFirst(lines.count - Self.maxLines) }
    }

    // MARK: Actions

    func decide(_ decision: Decision, note: String?) {
        guard let client, let req = pending else { return }
        perform { try await client.respond(to: req, decision: decision, note: note) }
    }

    func pause() {
        guard let client else { return }
        perform {
            let now = try await client.pause()
            if !now { self.pauseQueued = true }
        }
    }

    func steer(_ kind: SteerKind, text: String) {
        guard let client else { return }
        perform { try await client.steer(kind, text: text) }
    }

    private func perform(_ work: @escaping @MainActor () async throws -> Void) {
        busy = true
        lastError = nil
        Task {
            defer { busy = false }
            do {
                try await work()
            } catch let e as LinkError where e.code == "already_resolved" || e.code == "no_pending_approval" {
                lastError = "Someone else answered this turn first."
            } catch {
                lastError = error.localizedDescription
            }
        }
    }
}
