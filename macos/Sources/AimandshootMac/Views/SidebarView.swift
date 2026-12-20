import AimandshootLink
import AppKit
import SwiftUI

struct SidebarView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.openWindow) private var openWindow

    private var waiting: [SessionEntry] { model.sessions.filter { $0.state == "waiting_approval" } }
    private var others: [SessionEntry] { model.sessions.filter { $0.state != "waiting_approval" } }

    var body: some View {
        List(selection: Binding(get: { model.selection }, set: { model.selection = $0 })) {
            if !waiting.isEmpty {
                Section("Waiting for You") {
                    ForEach(waiting) { row($0) }
                }
            }
            Section("Sessions") {
                ForEach(others) { row($0) }
            }
        }
        .listStyle(.sidebar)
        .overlay {
            if model.sessions.isEmpty {
                ContentUnavailableView {
                    Label("No Running Sessions", systemImage: "bolt.horizontal.circle")
                } description: {
                    Text("Sessions started with `aimandshoot start` on this Mac appear here.")
                }
            }
        }
        .toolbar {
            ToolbarItem {
                Button {
                    model.showNewSession = true
                } label: {
                    Label("New Session", systemImage: "plus")
                }
                .help("Start a headless session in a project folder")
            }
        }
    }

    private func row(_ e: SessionEntry) -> some View {
        SessionRow(entry: e)
            .tag(e.id)
            .contextMenu {
                Button("Open in New Window") { openWindow(value: e.id) }
                Button("Show Project in Finder") {
                    NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: e.projectRoot)])
                }
                Button("Copy Session ID") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(e.sessionID, forType: .string)
                }
                Divider()
                Button("Detach") { model.detach(e.id) }
                    .disabled(model.model(for: e.id) == nil)
            }
    }
}

struct SessionRow: View {
    let entry: SessionEntry

    var body: some View {
        HStack(spacing: 8) {
            StateIcon(state: entry.state)
            VStack(alignment: .leading, spacing: 2) {
                Text(entry.projectName)
                    .lineLimit(1)
                Text(subtitle)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(entry.projectName), \(StateIcon.label(for: entry.state))")
    }

    private var subtitle: String {
        var parts = [StateIcon.label(for: entry.state)]
        if entry.headless == true { parts.append("headless") }
        parts.append("pid \(entry.pid)")
        return parts.joined(separator: " · ")
    }
}

struct StateIcon: View {
    let state: String

    static func label(for state: String) -> String {
        switch state {
        case "waiting_approval": return "Waiting for approval"
        case "running": return "Running"
        case "ended": return "Ended"
        case "idle": return "Idle"
        default: return "Starting"
        }
    }

    var body: some View {
        Image(systemName: symbol)
            .foregroundStyle(color)
            .imageScale(.medium)
            .accessibilityHidden(true)
    }

    private var symbol: String {
        switch state {
        case "waiting_approval": return "exclamationmark.circle.fill"
        case "running": return "circle.fill"
        case "ended": return "stop.circle"
        default: return "circle.dashed"
        }
    }

    private var color: Color {
        switch state {
        case "waiting_approval": return .orange
        case "running": return .green
        default: return .secondary
        }
    }
}
