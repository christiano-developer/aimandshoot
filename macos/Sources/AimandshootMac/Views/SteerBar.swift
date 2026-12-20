import AimandshootLink
import SwiftUI

/// Steering, the same three channels as the CLI's prompt box:
/// a note lasts one turn, a task is queued (/do), a constraint lasts the project.
struct SteerBar: View {
    let session: SessionModel
    // View state is stored as plain `State` values, not with the `@State`
    // attribute: in newer SDKs `@State` is a macro whose plugin ships only with
    // Xcode, so the attribute breaks builds that use Command Line Tools alone.
    private let kindState = State(wrappedValue: SteerKind.note)
    private let textState = State(wrappedValue: "")
    private var kind: SteerKind { kindState.wrappedValue }
    private var text: String { textState.wrappedValue }

    private var trimmed: String { text.trimmingCharacters(in: .whitespacesAndNewlines) }

    var body: some View {
        HStack(spacing: 8) {
            Picker("Send as", selection: kindState.projectedValue) {
                Text("Note").tag(SteerKind.note).help("Steers the next turn only")
                Text("Task").tag(SteerKind.task).help("Queued; starts after the current turn")
                Text("Rule").tag(SteerKind.constraint).help("A standing constraint for the whole project")
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .fixedSize()

            TextField(prompt, text: textState.projectedValue)
                .textFieldStyle(.roundedBorder)
                .onSubmit(send)

            Button(action: send) {
                Label("Send", systemImage: "arrow.up.circle.fill")
                    .labelStyle(.iconOnly)
                    .imageScale(.large)
            }
            .buttonStyle(.borderless)
            .disabled(trimmed.isEmpty || !session.isAttached)
            .help("Send to the session")
        }
        .padding(10)
        .background(.bar)
    }

    private var prompt: String {
        switch kind {
        case .note: return "Note for the next turn"
        case .task: return "Queue a task"
        case .constraint: return "Add a rule for the whole project"
        }
    }

    private func send() {
        guard !trimmed.isEmpty else { return }
        session.steer(kind, text: trimmed)
        textState.wrappedValue = ""
    }
}
