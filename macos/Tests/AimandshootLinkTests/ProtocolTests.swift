import XCTest
@testable import AimandshootLink

final class ProtocolTests: XCTestCase {
    func testFramerSplitsLinesAcrossChunks() throws {
        var f = LineFramer()
        XCTAssertEqual(try f.append(Data("{\"a\":1}\n{\"b\"".utf8)).count, 1)
        let rest = try f.append(Data(":2}\n\n".utf8))
        XCTAssertEqual(rest.count, 1)
        XCTAssertEqual(String(data: rest[0], encoding: .utf8), "{\"b\":2}")
    }

    func testFramerRejectsEndlessLine() {
        var f = LineFramer()
        let chunk = Data(repeating: 0x61, count: 1024 * 1024)
        XCTAssertThrowsError(try { for _ in 0..<10 { _ = try f.append(chunk) } }())
    }

    func testRequestEncodingUsesIntegerIDs() throws {
        let data = try FrameCodec.encodeRequest(id: 7, method: "ping", params: ["n": 3])
        let text = String(data: data, encoding: .utf8)!
        XCTAssertTrue(text.hasSuffix("\n"))
        XCTAssertTrue(text.contains("\"id\":7"))
        XCTAssertFalse(text.contains("7.0"))
        XCTAssertTrue(text.contains("\"n\":3"))
    }

    func testDecodesErrorResponse() throws {
        let line = Data(#"{"id":2,"type":"response","ok":false,"error":{"code":"already_resolved","message":"someone else answered first"}}"#.utf8)
        let f = try FrameCodec.decode(line)
        XCTAssertEqual(f.ok, false)
        XCTAssertEqual(f.error?.code, "already_resolved")
    }

    func testDecodesApprovalEvent() throws {
        let line = Data(#"""
        {"type":"event","seq":12,"event":"approval.requested","ts":1.5,"data":{"approval_id":"abc123","turn":1,"kind":"turn","what_was_done":"Created Todo model","next_task":"implement storage","files":[{"path":"src/models.py","change":"added","diff":"--- /dev/null\n+++ b/src/models.py\n+class Todo:\n","truncated":false}],"tests_passed":false,"test_output":"1 failed","plan_diff":"","retry_count":0,"auto":false,"future_field":{"x":1}}}
        """#.utf8)
        let f = try FrameCodec.decode(line)
        let ev = try XCTUnwrap(LinkEvent(frame: f))
        XCTAssertEqual(ev.name, "approval.requested")
        let req = try ev.data.decode(ApprovalRequest.self)
        XCTAssertEqual(req.approvalID, "abc123")
        XCTAssertEqual(req.files.first?.change, "added")
        XCTAssertEqual(req.testsPassed, false)
    }

    func testDecodesRegistryEntryIgnoringUnknownFields() throws {
        let json = Data(#"{"session_id":"9a5e3b7096d84d6c9f34cd8230e18be3","pid":2327,"socket":"/tmp/x.sock","project_root":"/tmp/demo","project_name":"demo","token":"t","started_at":1766210000.5,"protocol":1,"version":"0.1.0","state":"waiting_approval","headless":true,"updated_at":1.0,"new_thing":true}"#.utf8)
        let e = try JSONDecoder().decode(SessionEntry.self, from: json)
        XCTAssertEqual(e.shortID, "9a5e3b70")
        XCTAssertEqual(e.state, "waiting_approval")
        XCTAssertEqual(e.protocolVersion, linkProtocolVersion)
    }

    func testDecodesPlanAndStatus() throws {
        let plan: JSONValue = .object([
            "phases": .array([.object([
                "number": 1, "title": "Core",
                "tasks": .array([.object(["name": "create Todo model", "status": "complete"])]),
            ])]),
            "active_phase": 1, "active_task": .null,
        ])
        let p = try plan.decode(SessionPlan.self)
        XCTAssertEqual(p.phases.first?.tasks.first?.status, "complete")
        let status: JSONValue = .object(["turn": 2, "operation": "calling builder...", "session_cost": .number(0.05)])
        let s = try status.decode(SessionStatus.self)
        XCTAssertEqual(s.turn, 2)
        XCTAssertEqual(s.sessionCost, 0.05)
    }

    func testJSONValueRoundTrip() throws {
        let v: JSONValue = .object(["a": .array([1, "x", true, .null]), "b": .number(1.25)])
        let back = try JSONDecoder().decode(JSONValue.self, from: JSONEncoder().encode(v))
        XCTAssertEqual(back, v)
    }

    func testDecisionNotes() {
        XCTAssertTrue(Decision.reject.needsNote)
        XCTAssertTrue(Decision.replan.needsNote)
        XCTAssertFalse(Decision.approve.needsNote)
    }
}
