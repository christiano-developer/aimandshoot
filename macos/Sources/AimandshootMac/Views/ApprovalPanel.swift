import AimandshootLink
import SwiftUI

/// The pending turn: what changed, test result, and the decision.
/// Non-modal on purpose — the transcript stays readable while deciding.
struct ApprovalPanel: View {
    let session: SessionModel
    let request: ApprovalRequest
    // View state is stored as plain `State` values, not with the `@State`
    // attribute: in newer SDKs `@State` is a macro whose plugin ships only with
    // Xcode, so the attribute breaks builds that use Command Line Tools alone.
    private let noteState = State(wrappedValue: "")
    private var note: String { noteState.wrappedValue }
    @FocusState private var noteFocused: Bool

    private var trimmedNote: String { note.trimmingCharacters(in: .whitespacesAndNewlines) }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .firstTextBaseline) {
                Text(request.kind == "plan_update" ? "Plan Update" : "Turn \(request.turn)")
                    .font(.headline)
                if let retries = request.retryCount, retries > 0 {
                    Text("Retry \(retries)").font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                if let passed = request.testsPassed {
                    Label(passed ? "Tests passed" : "Tests failed",
                          systemImage: passed ? "checkmark.circle.fill" : "xmark.octagon.fill")
                        .foregroundStyle(passed ? .green : .red)
                        .font(.callout)
                }
            }

            Text(request.whatWasDone.isEmpty ? "No summary" : request.whatWasDone)
                .textSelection(.enabled)

            if !request.files.isEmpty {
                ScrollView {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(request.files) { file in
                            DisclosureGroup {
                                DiffView(diff: file.diff, truncated: file.truncated == true)
                            } label: {
                                FileLabel(file: file)
                            }
                        }
                    }
                }
                .frame(maxHeight: 220)
            }

            if let output = request.testOutput, !output.isEmpty {
                DisclosureGroup("Test Output") {
                    ScrollView {
                        Text(output)
                            .font(.system(.caption, design: .monospaced))
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .textSelection(.enabled)
                    }
                    .frame(maxHeight: 140)
                }
            }

            if let next = request.nextTask {
                LabeledContent("Next", value: next)
                    .font(.callout)
            }

            TextField("Note for the next turn — or why you're rejecting or replanning",
                      text: noteState.projectedValue, axis: .vertical)
                .lineLimit(1...4)
                .textFieldStyle(.roundedBorder)
                .focused($noteFocused)

            HStack {
                Button("Pause") { session.decide(.pause, note: nil) }
                    .help("Stop after this turn; resume later with `aimandshoot resume`")
                Spacer()
                Button("Replan") { session.decide(.replan, note: trimmedNote) }
                    .disabled(trimmedNote.isEmpty)
                    .help(trimmedNote.isEmpty ? "Write the reason in the note first" : "Ask the architect for a new plan")
                Button("Reject") { session.decide(.reject, note: trimmedNote) }
                    .disabled(trimmedNote.isEmpty)
                    .help(trimmedNote.isEmpty ? "Write the reason in the note first" : "Undo this turn and retry with your note")
                Button("Approve") { session.decide(.approve, note: trimmedNote) }
                    .buttonStyle(.borderedProminent)
                    .help("Approve this turn (⌘↩). The note, if any, steers the next turn.")
            }
            .disabled(session.busy || !session.isAttached)
        }
        .padding(12)
        .background(.regularMaterial)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Turn \(request.turn) waiting for approval")
    }
}

struct FileLabel: View {
    let file: FileChange
    var body: some View {
        HStack(spacing: 6) {
            Image(systemName: symbol).foregroundStyle(color).accessibilityHidden(true)
            Text(file.path).font(.system(.callout, design: .monospaced)).lineLimit(1)
        }
        .accessibilityLabel("\(file.change) \(file.path)")
    }
    private var symbol: String {
        switch file.change {
        case "added": return "plus.square"
        case "deleted": return "minus.square"
        default: return "pencil.line"
        }
    }
    private var color: Color {
        switch file.change {
        case "added": return .green
        case "deleted": return .red
        default: return .orange
        }
    }
}

struct DiffView: View {
    let diff: String
    let truncated: Bool

    var body: some View {
        ScrollView(.horizontal) {
            VStack(alignment: .leading, spacing: 0) {
                ForEach(Array(diff.split(separator: "\n", omittingEmptySubsequences: false).enumerated()), id: \.offset) { _, line in
                    Text(line.isEmpty ? " " : String(line))
                        .font(.system(.caption, design: .monospaced))
                        .padding(.horizontal, 6)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(background(for: line))
                }
                if truncated {
                    Text("Diff truncated").font(.caption).foregroundStyle(.secondary).padding(6)
                }
            }
            .textSelection(.enabled)
        }
        .background(Color(nsColor: .textBackgroundColor))
        .clipShape(RoundedRectangle(cornerRadius: 6))
    }

    private func background(for line: Substring) -> Color {
        if line.hasPrefix("+++") || line.hasPrefix("---") { return .clear }
        if line.hasPrefix("+") { return .green.opacity(0.15) }
        if line.hasPrefix("-") { return .red.opacity(0.15) }
        if line.hasPrefix("@@") { return .blue.opacity(0.10) }
        return .clear
    }
}
