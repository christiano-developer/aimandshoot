import AimandshootLink
import SwiftUI

struct PlanInspector: View {
    let session: SessionModel

    var body: some View {
        List {
            Section("Status") {
                LabeledContent("State", value: StateIcon.label(for: session.state))
                if let s = session.status {
                    if let turn = s.turn { LabeledContent("Turn", value: "\(turn)") }
                    if let model = s.model, model != "—" { LabeledContent("Model", value: model) }
                    if let cost = s.sessionCost {
                        if let budget = s.budgetLimit, budget > 0 {
                            Gauge(value: min(cost, budget), in: 0...budget) {
                                Text("Cost")
                            } currentValueLabel: {
                                Text(cost, format: .currency(code: "USD").precision(.fractionLength(2...4)))
                            }
                            .help("Session cost against the budget limit")
                        } else {
                            LabeledContent("Cost", value: cost, format: .currency(code: "USD"))
                        }
                    }
                    if let i = s.inputTokens, let o = s.outputTokens, i + o > 0 {
                        LabeledContent("Tokens", value: "\(i.formatted()) in · \(o.formatted()) out")
                    }
                }
                LabeledContent("Project") {
                    Text(session.entry.projectRoot)
                        .lineLimit(1)
                        .truncationMode(.head)
                        .help(session.entry.projectRoot)
                }
            }

            if let plan = session.plan, !plan.phases.isEmpty {
                ForEach(plan.phases) { phase in
                    Section("Phase \(phase.number): \(phase.title)") {
                        ForEach(Array(phase.tasks.enumerated()), id: \.offset) { _, task in
                            Label {
                                Text(task.name)
                                    .foregroundStyle(task.status == "complete" ? .secondary : .primary)
                            } icon: {
                                Image(systemName: icon(task.status))
                                    .foregroundStyle(task.status == "complete" ? .green : task.status == "active" ? .accentColor : .secondary)
                            }
                            .accessibilityLabel("\(task.name), \(task.status)")
                        }
                    }
                }
            } else {
                Section("Plan") {
                    Text("No plan yet").foregroundStyle(.secondary)
                }
            }
        }
        .listStyle(.sidebar)
    }

    private func icon(_ status: String) -> String {
        switch status {
        case "complete": return "checkmark.circle.fill"
        case "active": return "arrow.right.circle.fill"
        default: return "circle"
        }
    }
}
