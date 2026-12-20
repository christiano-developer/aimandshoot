import XCTest
@testable import AimandshootLink

/// Talks to a real Python CLI session. Runs only when AIMANDSHOOT_INTEROP=1
/// and a headless mock session is already running (the macOS CI job starts
/// one with `aimandshoot start --headless` in a seeded mock project).
final class InteropTests: XCTestCase {
    func testApproveATurnFromSwift() async throws {
        guard ProcessInfo.processInfo.environment["AIMANDSHOOT_INTEROP"] == "1" else {
            throw XCTSkip("set AIMANDSHOOT_INTEROP=1 with a headless session running")
        }
        let dir = Registry.sessionsDirectory()
        var sessions: [SessionEntry] = []
        for _ in 0..<50 where sessions.isEmpty {
            sessions = Registry.list(in: dir)
            if sessions.isEmpty { try await Task.sleep(nanoseconds: 200_000_000) }
        }
        let entry = try XCTUnwrap(sessions.first, "no live session in \(dir.path)")

        let client = SessionClient(entry: entry, clientName: "swift-interop")
        let hello = try await client.connect()
        XCTAssertEqual(hello.protocolVersion, linkProtocolVersion)
        // One iterator for the whole test: an AsyncStream has a single consumer.
        var events = client.events.makeAsyncIterator()
        func next(_ name: String) async -> LinkEvent? {
            while let ev = await events.next() {
                if ev.name == name { return ev }
            }
            return nil
        }

        // The approval may already be pending (in the snapshot) or arrive later.
        var approval = hello.pendingApproval
        if approval == nil, let ev = await next("approval.requested") {
            approval = try ev.data.decode(ApprovalRequest.self)
        }
        let req = try XCTUnwrap(approval)
        XCTAssertFalse(req.files.isEmpty)

        // A reject with no note is refused by the CLI, not silently sent.
        do {
            try await client.respond(to: req, decision: .reject, note: nil)
            XCTFail("reject without a note should fail")
        } catch let e as LinkError {
            XCTAssertEqual(e.code, "invalid_decision")
        }

        try await client.steer(.constraint, text: "keep it dependency-free")
        try await client.respond(to: req, decision: .approve, note: "from Swift")
        let resolved = await next("approval.resolved")
        XCTAssertEqual(resolved?.data["by"]?.stringValue, "swift-interop")
        XCTAssertEqual(resolved?.data["decision"]?.stringValue, "approve")
        client.close()
    }
}
