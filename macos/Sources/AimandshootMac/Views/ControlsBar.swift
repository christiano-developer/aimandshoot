import AimandshootLink
import SwiftUI

/// The floating controls under the transcript: the decision for a pending
/// turn and the steering field. On macOS 26 they are Liquid Glass controls in
/// one container over the content; earlier, a bar with the system material.
struct ControlsBar: View {
    let session: SessionModel

    var body: some View {
        if LiquidGlass.isAvailable {
            GlassGroup(spacing: 12) {
                VStack(spacing: 10) {
                    if session.pending != nil {
                        DecisionControls(session: session)
                    }
                    SteerBar(session: session)
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
        } else {
            VStack(spacing: 0) {
                Divider()
                if session.pending != nil {
                    DecisionControls(session: session)
                        .padding(.horizontal, 10)
                        .padding(.top, 10)
                }
                SteerBar(session: session)
                    .padding(10)
            }
            .background(.bar)
        }
    }
}

/// Note + Pause / Replan / Reject / Approve for the pending turn.
struct DecisionControls: View {
    let session: SessionModel
    @FocusState private var noteFocused: Bool

    private var trimmed: String {
        session.decisionNote.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    @ViewBuilder
    private var noteField: some View {
        let field = TextField(
            "Note for the next turn — or why you're rejecting or replanning",
            text: Binding(get: { session.decisionNote }, set: { session.decisionNote = $0 }),
            axis: .vertical
        )
        .lineLimit(1...4)
        .focused($noteFocused)
        if LiquidGlass.isAvailable {
            field
                .textFieldStyle(.plain)
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .glassCapsule(interactive: true)
        } else {
            field.textFieldStyle(.roundedBorder)
        }
    }

    var body: some View {
        HStack(spacing: 8) {
            noteField

            Button("Pause") { session.decide(.pause, note: nil) }
                .secondaryActionStyle()
                .help("Stop after this turn; resume later with `aimandshoot resume`")
            Button("Replan") { session.decide(.replan, note: trimmed) }
                .secondaryActionStyle()
                .disabled(trimmed.isEmpty)
                .help(trimmed.isEmpty ? "Write the reason in the note first" : "Ask the architect for a new plan")
            Button("Reject") { session.decide(.reject, note: trimmed) }
                .secondaryActionStyle()
                .disabled(trimmed.isEmpty)
                .help(trimmed.isEmpty ? "Write the reason in the note first" : "Undo this turn and retry with your note")
            Button("Approve") { session.decide(.approve, note: trimmed) }
                .primaryActionStyle()
                .help("Approve this turn (⌘↩). The note, if any, steers the next turn.")
        }
        .controlSize(.large)
        .disabled(session.busy || !session.isAttached)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Decision for the pending turn")
    }
}
