import Foundation

/// The result of `hello`: protocol version and a consistent snapshot of the
/// session. Every event after `snapshot.seq` follows on `events`.
public struct HelloResult: Sendable {
    public let protocolVersion: Int
    public let server: String
    public let snapshot: JSONValue

    public var state: String? { snapshot["state"]?.stringValue }
    public var seq: Int { snapshot["seq"]?.intValue ?? 0 }
    public var status: SessionStatus? { try? snapshot["status"]?.decode(SessionStatus.self) }
    public var plan: SessionPlan? {
        guard let p = snapshot["plan"], p["phases"] != nil else { return nil }
        return try? p.decode(SessionPlan.self)
    }
    public var pendingApproval: ApprovalRequest? {
        guard let a = snapshot["pending_approval"], a != .null else { return nil }
        return try? a.decode(ApprovalRequest.self)
    }
    public var recentLogs: [LinkEvent] {
        guard case .array(let items)? = snapshot["recent_logs"] else { return [] }
        return items.compactMap(LinkEvent.init(json:))
    }
    public var clients: Int { snapshot["clients"]?.intValue ?? 0 }
}

/// One connection to one CLI session.
///
/// A dedicated thread reads frames; responses complete the matching `call`,
/// events are delivered on `events` in sequence order. Thread-safe.
public final class SessionClient: @unchecked Sendable {
    public let entry: SessionEntry
    public let clientName: String
    public let events: AsyncStream<LinkEvent>

    private let eventSink: AsyncStream<LinkEvent>.Continuation
    private let lock = NSLock()
    private var socket: UnixSocket?
    private var nextID = 0
    private var pending: [Int: CheckedContinuation<JSONValue, Error>] = [:]
    private var finished = false

    public init(entry: SessionEntry, clientName: String) {
        self.entry = entry
        self.clientName = clientName
        var sink: AsyncStream<LinkEvent>.Continuation!
        self.events = AsyncStream(bufferingPolicy: .bufferingNewest(10_000)) { sink = $0 }
        self.eventSink = sink
    }

    /// Connect, authenticate with the registry token and subscribe.
    public func connect() async throws -> HelloResult {
        guard let token = entry.token else {
            throw LinkError(code: "unauthorized", message: "The registry entry has no token.")
        }
        let sock = try UnixSocket.connect(path: entry.socket)
        lock.lock()
        socket = sock
        lock.unlock()
        let reader = Thread { [weak self] in self?.readLoop(sock) }
        reader.name = "aimandshoot-link-\(entry.shortID)"
        reader.start()

        let result = try await call("hello", [
            "protocol": .number(Double(linkProtocolVersion)),
            "client": .string(clientName),
            "token": .string(token),
            "subscribe": true,
        ])
        return HelloResult(
            protocolVersion: result["protocol"]?.intValue ?? 0,
            server: result["server"]?.stringValue ?? "",
            snapshot: result["snapshot"] ?? .null
        )
    }

    @discardableResult
    public func call(_ method: String, _ params: [String: JSONValue] = [:]) async throws -> JSONValue {
        lock.lock()
        guard let sock = socket, !finished else {
            lock.unlock()
            throw LinkError.disconnected
        }
        nextID += 1
        let id = nextID
        lock.unlock()

        let data = try FrameCodec.encodeRequest(id: id, method: method, params: params)
        return try await withCheckedThrowingContinuation { cont in
            lock.lock()
            pending[id] = cont
            lock.unlock()
            do {
                try sock.write(data)
            } catch {
                lock.lock()
                let c = pending.removeValue(forKey: id)
                lock.unlock()
                c?.resume(throwing: error)
            }
        }
    }

    // MARK: Convenience

    public func respond(to approval: ApprovalRequest, decision: Decision, note: String?) async throws {
        var params: [String: JSONValue] = [
            "approval_id": .string(approval.approvalID),
            "decision": .string(decision.rawValue),
        ]
        if let note, !note.isEmpty { params["note"] = .string(note) }
        try await call("approval.respond", params)
    }

    /// Returns true if the pause applied now, false if it waits for the next decision.
    public func pause() async throws -> Bool {
        let r = try await call("run.pause")
        return r["applied"]?.stringValue == "now"
    }

    public func steer(_ kind: SteerKind, text: String) async throws {
        try await call("steer.\(kind.rawValue)", ["text": .string(text)])
    }

    public func close() {
        lock.lock()
        let sock = socket
        lock.unlock()
        sock?.close()
    }

    // MARK: Reading

    private func readLoop(_ sock: UnixSocket) {
        var framer = LineFramer()
        let size = 64 * 1024
        let buffer = UnsafeMutableRawBufferPointer.allocate(byteCount: size, alignment: 1)
        defer { buffer.deallocate() }
        loop: while true {
            let n = sock.read(into: buffer)
            if n <= 0 { break }
            do {
                for line in try framer.append(Data(bytes: buffer.baseAddress!, count: n)) {
                    guard let frame = try? FrameCodec.decode(line) else { continue }
                    dispatch(frame)
                }
            } catch {
                break loop
            }
        }
        finish()
    }

    private func dispatch(_ frame: Frame) {
        if frame.type == "response", let id = frame.id {
            lock.lock()
            let cont = pending.removeValue(forKey: id)
            lock.unlock()
            if frame.ok == true {
                cont?.resume(returning: frame.result ?? .null)
            } else {
                let e = frame.error
                cont?.resume(throwing: LinkError(code: e?.code ?? "error", message: e?.message ?? ""))
            }
        } else if let event = LinkEvent(frame: frame) {
            eventSink.yield(event)
        }
    }

    private func finish() {
        lock.lock()
        finished = true
        let waiting = pending
        pending.removeAll()
        let sock = socket
        lock.unlock()
        sock?.close()
        for (_, c) in waiting { c.resume(throwing: LinkError.disconnected) }
        eventSink.finish()
    }
}
