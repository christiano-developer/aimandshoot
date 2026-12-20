import AimandshootLink
import SwiftUI

struct SessionView: View {
    @Bindable var session: SessionModel
    @SceneStorage("showInspector") private var showInspector = true

    var body: some View {
        VStack(spacing: 0) {
            if case .disconnected(let reason) = session.connection {
                Banner(text: reason, systemImage: "bolt.horizontal.circle", tint: .secondary) {
                    if session.state != "ended" {
                        Button("Reconnect") { session.reconnect() }
                    }
                }
            }
            if let err = session.lastError {
                Banner(text: err, systemImage: "exclamationmark.triangle.fill", tint: .orange) {
                    Button("Dismiss") { session.lastError = nil }
                }
            }
            TranscriptView(lines: session.lines)
            if let req = session.pending {
                Divider()
                ApprovalPanel(session: session, request: req)
                    .id(req.approvalID)  // fresh note field for every turn
            }
            Divider()
            SteerBar(session: session)
        }
        .navigationTitle(session.entry.projectName)
        .navigationSubtitle(subtitle)
        .inspector(isPresented: $showInspector) {
            PlanInspector(session: session)
                .inspectorColumnWidth(min: 220, ideal: 280, max: 400)
        }
        .toolbar {
            ToolbarItemGroup {
                Button {
                    session.pause()
                } label: {
                    Label(session.pauseQueued ? "Pause Queued" : "Pause",
                          systemImage: session.pauseQueued ? "pause.circle.fill" : "pause.circle")
                }
                .help(session.pauseQueued
                      ? "The session pauses at its next decision point"
                      : "Pause now, or at the next decision if a turn is running")
                .disabled(!session.isAttached || session.state == "ended")

                Button {
                    showInspector.toggle()
                } label: {
                    Label("Plan", systemImage: "sidebar.right")
                }
                .help("Show or hide the plan and status")
            }
        }
    }

    private var subtitle: String {
        var parts: [String] = []
        if let t = session.status?.turn, t > 0 { parts.append("Turn \(t)") }
        if let op = session.status?.operation, !op.isEmpty, session.state != "ended" { parts.append(op) }
        if session.state == "ended" { parts.append("Ended") }
        if session.otherClients > 0 {
            parts.append(session.otherClients == 1 ? "1 other viewer" : "\(session.otherClients) other viewers")
        }
        return parts.joined(separator: " · ")
    }
}

struct Banner<Actions: View>: View {
    let text: String
    let systemImage: String
    let tint: Color
    @ViewBuilder var actions: Actions

    var body: some View {
        HStack {
            Label(text, systemImage: systemImage)
                .foregroundStyle(tint)
            Spacer()
            actions
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 6)
        .background(.bar)
    }
}

struct TranscriptView: View {
    let lines: [LogLine]

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 3) {
                    ForEach(lines) { line in
                        Text(line.text)
                            .font(.system(.callout, design: .monospaced))
                            .foregroundStyle(color(line.kind))
                            .fontWeight(line.kind == .event ? .medium : .regular)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .textSelection(.enabled)
                            .id(line.id)
                    }
                }
                .padding(12)
            }
            .onChange(of: lines.last?.id) { _, last in
                if let last { withAnimation(.easeOut(duration: 0.15)) { proxy.scrollTo(last, anchor: .bottom) } }
            }
            .onAppear { if let last = lines.last?.id { proxy.scrollTo(last, anchor: .bottom) } }
        }
        .overlay {
            if lines.isEmpty {
                Text("Waiting for activity…").foregroundStyle(.secondary)
            }
        }
    }

    private func color(_ kind: LogLine.Kind) -> Color {
        switch kind {
        case .error: return .red
        case .warning: return .orange
        case .success: return .green
        case .event: return .primary
        case .log: return .secondary
        }
    }
}
