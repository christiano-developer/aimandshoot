import AimandshootLink
import SwiftUI
import UniformTypeIdentifiers

struct ContentView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        NavigationSplitView {
            SidebarView()
                .navigationSplitViewColumnWidth(min: 220, ideal: 260)
        } detail: {
            if let id = model.selection {
                SessionDetailView(sessionID: id)
            } else {
                ContentUnavailableView {
                    Label("No Session Selected", systemImage: "terminal")
                } description: {
                    Text(model.sessions.isEmpty
                         ? "Start a session with `aimandshoot start` in Terminal, or choose File ▸ New Session."
                         : "Choose a running session in the sidebar.")
                }
            }
        }
        .onChange(of: model.selection) { _, id in
            if let id { model.open(id) }
        }
        .fileImporter(isPresented: Binding(get: { model.showNewSession }, set: { model.showNewSession = $0 }), allowedContentTypes: [.folder]) { result in
            if case .success(let url) = result { model.launchSession(in: url) }
        }
        .alert("Couldn't Start the Session", isPresented: Binding(
            get: { model.launchError != nil },
            set: { if !$0 { model.launchError = nil } }
        )) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(model.launchError ?? "")
        }
    }
}

/// A session shown in a window of its own.
struct SessionWindow: View {
    let sessionID: String
    var body: some View {
        SessionDetailView(sessionID: sessionID)
    }
}

struct SessionDetailView: View {
    @Environment(AppModel.self) private var model
    let sessionID: String

    var body: some View {
        Group {
            if let session = model.model(for: sessionID) {
                SessionView(session: session)
            } else if model.entry(for: sessionID) == nil {
                ContentUnavailableView(
                    "Session Ended",
                    systemImage: "stop.circle",
                    description: Text("This session is no longer running.")
                )
            } else {
                ProgressView("Attaching…")
            }
        }
        .task(id: sessionID) { model.open(sessionID) }
    }
}
