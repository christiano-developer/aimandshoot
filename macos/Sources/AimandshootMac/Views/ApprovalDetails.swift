import AimandshootLink
import SwiftUI

/// What the pending turn did: summary, files with diffs, tests, next task.
/// This is content, so it stays plain; the decision buttons are in the
/// floating controls (ControlsBar). Non-modal: the transcript stays readable.
struct ApprovalDetails: View {
    let request: ApprovalRequest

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
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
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
