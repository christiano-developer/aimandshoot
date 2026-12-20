import Foundation

/// Protocol version this client speaks. Must match `link/protocol.py`.
public let linkProtocolVersion = 1

/// One line on the wire: a response or an event (the app never receives requests).
public struct Frame: Decodable, Sendable {
    public let type: String
    public let id: Int?
    public let ok: Bool?
    public let result: JSONValue?
    public let error: ErrorBody?
    public let seq: Int?
    public let event: String?
    public let ts: Double?
    public let data: JSONValue?

    public struct ErrorBody: Decodable, Sendable {
        public let code: String
        public let message: String
    }
}

public struct LinkEvent: Sendable, Identifiable {
    public let seq: Int
    public let name: String
    public let ts: Double
    public let data: JSONValue
    public var id: Int { seq }

    public init(seq: Int, name: String, ts: Double, data: JSONValue) {
        self.seq = seq
        self.name = name
        self.ts = ts
        self.data = data
    }

    init?(frame: Frame) {
        guard frame.type == "event", let seq = frame.seq, let name = frame.event else { return nil }
        self.init(seq: seq, name: name, ts: frame.ts ?? 0, data: frame.data ?? .null)
    }

    /// Re-decode one of the entries of a snapshot's `recent_logs`.
    public init?(json: JSONValue) {
        guard let seq = json["seq"]?.intValue, let name = json["event"]?.stringValue else { return nil }
        self.init(seq: seq, name: name, ts: json["ts"]?.doubleValue ?? 0, data: json["data"] ?? .null)
    }
}

/// A registry entry: `<runtime>/sessions/<id>.json`.
public struct SessionEntry: Codable, Hashable, Sendable, Identifiable {
    public let sessionID: String
    public let pid: Int32
    public let socket: String
    public let projectRoot: String
    public let projectName: String
    public let token: String?
    public let startedAt: Double
    public let protocolVersion: Int
    public let version: String?
    public let state: String
    public let headless: Bool?

    public var id: String { sessionID }
    public var shortID: String { String(sessionID.prefix(8)) }

    enum CodingKeys: String, CodingKey {
        case sessionID = "session_id"
        case pid, socket, token, version, state, headless
        case projectRoot = "project_root"
        case projectName = "project_name"
        case startedAt = "started_at"
        case protocolVersion = "protocol"
    }
}

public struct FileChange: Decodable, Hashable, Sendable, Identifiable {
    public let path: String
    public let change: String  // added | modified | deleted
    public let diff: String
    public let truncated: Bool?
    public var id: String { path }
}

/// `approval.requested` — a finished turn waiting for a decision.
public struct ApprovalRequest: Decodable, Hashable, Sendable, Identifiable {
    public let approvalID: String
    public let turn: Int
    public let kind: String  // turn | plan_update
    public let whatWasDone: String
    public let nextTask: String?
    public let files: [FileChange]
    public let testsPassed: Bool?
    public let testOutput: String?
    public let planDiff: String?
    public let retryCount: Int?
    public let auto: Bool?

    public var id: String { approvalID }

    enum CodingKeys: String, CodingKey {
        case approvalID = "approval_id"
        case turn, kind, files, auto
        case whatWasDone = "what_was_done"
        case nextTask = "next_task"
        case testsPassed = "tests_passed"
        case testOutput = "test_output"
        case planDiff = "plan_diff"
        case retryCount = "retry_count"
    }
}

/// `status` — mirrors the CLI dashboard's status band.
public struct SessionStatus: Decodable, Hashable, Sendable {
    public let turn: Int?
    public let model: String?
    public let operation: String?
    public let inputTokens: Int?
    public let outputTokens: Int?
    public let turnCost: Double?
    public let sessionCost: Double?
    public let budgetLimit: Double?
    public let retryCount: Int?
    public let status: String?

    enum CodingKeys: String, CodingKey {
        case turn, model, operation, status
        case inputTokens = "input_tokens"
        case outputTokens = "output_tokens"
        case turnCost = "turn_cost"
        case sessionCost = "session_cost"
        case budgetLimit = "budget_limit"
        case retryCount = "retry_count"
    }
}

public struct PlanTask: Decodable, Hashable, Sendable {
    public let name: String
    public let status: String  // complete | active | pending
}

public struct PlanPhase: Decodable, Hashable, Sendable, Identifiable {
    public let number: Int
    public let title: String
    public let tasks: [PlanTask]
    public var id: Int { number }
}

/// `plan` — phases and their tasks.
public struct SessionPlan: Decodable, Hashable, Sendable {
    public let phases: [PlanPhase]
    public let activePhase: Int?
    public let activeTask: String?

    enum CodingKeys: String, CodingKey {
        case phases
        case activePhase = "active_phase"
        case activeTask = "active_task"
    }
}

public enum Decision: String, Sendable, CaseIterable {
    case approve, reject, replan, pause

    /// The CLI refuses a reject or replan with no reason.
    public var needsNote: Bool { self == .reject || self == .replan }
}

public enum SteerKind: String, Sendable, CaseIterable, Identifiable {
    case note, task, constraint
    public var id: String { rawValue }
}

public struct LinkError: Error, LocalizedError, Sendable, Equatable {
    public let code: String
    public let message: String
    public init(code: String, message: String) {
        self.code = code
        self.message = message
    }
    public var errorDescription: String? { message.isEmpty ? code : message }

    public static let disconnected = LinkError(code: "disconnected", message: "The session closed the connection.")
}
