import SwiftUI
import AVKit
import AVFoundation

@MainActor final class MonitorModel: ObservableObject {
    @Published var connection: Connection? = Keychain.load()
    @Published var cameras: [Camera] = []
    @Published var error: String?
    @Published var updated: Date?
    private(set) var api: API?

    init() { if let connection { api = API(connection) } }

    func connect(_ value: Connection) async throws {
        let client = API(value)
        let list: [Camera] = try await client.get("/api/cameras")
        try Keychain.save(value)
        connection = value
        api = client
        cameras = list
        updated = .now
        error = nil
    }
    func forget() throws {
        try Keychain.clear()
        connection = nil
        api = nil
        cameras = []
        updated = nil
        error = nil
    }
    func refresh() async {
        guard let client = api else { return }
        do {
            let result: [Camera] = try await client.get("/api/cameras")
            guard api === client, !Task.isCancelled else { return }
            cameras = result
            updated = .now
            error = nil
        } catch {
            guard api === client, !Task.isCancelled else { return }
            cameras = []
            self.error = error.localizedDescription
        }
    }
}

@main struct MomcozyMonitorApp: App {
    @StateObject private var model = MonitorModel()
    init() {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("MomcozyPrivatePlayback")
        try? FileManager.default.removeItem(at: dir)
    }
    var body: some Scene {
        WindowGroup {
            RootView().environmentObject(model)
                .tint(Color(red: 0.22, green: 0.67, blue: 0.55))
        }
    }
}

struct RootView: View {
    @EnvironmentObject var model: MonitorModel
    @Environment(\.scenePhase) private var scene
    var body: some View {
        Group {
            if model.connection == nil {
                NavigationStack { ConnectionView() }
            } else {
                TabView {
                    Tab("Cameras", systemImage: "video.fill") {
                        NavigationStack { CamerasView() }
                    }
                    Tab("Activity", systemImage: "waveform.path") {
                        NavigationStack { ActivityView() }
                    }
                    Tab("Recordings", systemImage: "film.stack") {
                        NavigationStack { LibraryView() }
                    }
                    Tab("Settings", systemImage: "gearshape") {
                        NavigationStack { ConnectionView() }
                    }
                }
                .tabViewStyle(.sidebarAdaptable)
            }
        }
        .task(id: "\(model.connection?.address ?? "")-\(scene)") {
            guard scene == .active, model.connection != nil else { return }
            while !Task.isCancelled {
                await model.refresh()
                try? await Task.sleep(for: .seconds(5))
            }
        }
    }
}

struct ConnectionView: View {
    @EnvironmentObject var model: MonitorModel
    @State private var address = ""
    @State private var token = ""
    @State private var admin = ""
    @State private var allowHTTP = false
    @State private var busy = false
    @State private var status: String?
    @State private var confirmForget = false
    var body: some View {
        Form {
            Section {
                TextField("https://server:8080", text: $address)
                    .keyboardType(.URL).textContentType(.URL)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                SecureField("API token", text: $token)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                SecureField("Admin token (optional)", text: $admin)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                Toggle("Allow private HTTP", isOn: $allowHTTP)
            } header: { Text("Server connection") } footer: {
                Text("Use your existing Momcozy MCP dashboard address. HTTPS is recommended; HTTP is limited to private IPs and should only be used on trusted LAN or encrypted VPN.")
            }
            Section {
                Button {
                    busy = true; status = nil
                    Task {
                        defer { busy = false }
                        do {
                            let c = try Connection.validated(address, token: token, admin: admin, allowHTTP: allowHTTP)
                            try await model.connect(c)
                            status = "Connected to \(model.cameras.count) camera(s)."
                        } catch { status = error.localizedDescription }
                    }
                } label: {
                    HStack {
                        Text("Test & connect")
                        Spacer()
                        if busy { ProgressView() }
                    }
                }.disabled(busy || address.isEmpty || token.isEmpty)
                if let status { Text(status).font(.footnote).foregroundStyle(.secondary) }
            }
            if model.connection?.isAdmin == true {
                Section("Camera management") {
                    NavigationLink("Enroll camera") { EnrollmentView() }
                }
            }
            if model.connection != nil {
                Section {
                    Button("Forget server", role: .destructive) { confirmForget = true }
                }
            }
            Section("Notifications & privacy") {
                Text("Server-configured Home Assistant and ntfy notifications continue to work. This app does not yet register for native background push notifications.")
                Text("Live video, snapshots and history stay on your server unless you explicitly use an external service on the server. Credentials are stored in the device Keychain.")
                Text("Supplemental monitoring only. Detections can miss events and do not establish infant safety, breathing or absence. Keep your regular baby monitor available.")
            }.font(.footnote)
        }
        .navigationTitle(model.connection == nil ? "Nursery Monitor" : "Settings")
        .onAppear {
            if let c = model.connection {
                address = c.address; token = c.token; admin = c.adminToken
                allowHTTP = c.base.scheme == "http"
            }
        }
        .confirmationDialog("Forget this server and its saved tokens?", isPresented: $confirmForget, titleVisibility: .visible) {
            Button("Forget server", role: .destructive) {
                do { try model.forget(); address = ""; token = ""; admin = ""; status = nil }
                catch { status = error.localizedDescription }
            }
        }
    }
}

struct StatusBadge: View {
    let ready: Bool
    let connected: Bool
    var body: some View {
        Label(ready ? "Live" : connected ? "Waiting" : "Offline",
              systemImage: ready ? "circle.fill" : "circle")
            .font(.caption.weight(.semibold))
            .foregroundStyle(ready ? Color.green : Color.orange)
            .padding(.horizontal, 9).padding(.vertical, 5)
            .background(.thinMaterial, in: Capsule())
    }
}

struct CamerasView: View {
    @EnvironmentObject var model: MonitorModel
    @Environment(\.scenePhase) private var scene
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    var body: some View {
        GeometryReader { geometry in
            let count = MonitorLayout.cameraColumnCount(
                width: geometry.size.width,
                accessibility: dynamicTypeSize.isAccessibilitySize,
                cameraCount: model.cameras.count
            )
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if let error = model.error {
                        ContentUnavailableView("Connection unavailable", systemImage: "wifi.slash", description: Text(error))
                    } else if model.cameras.isEmpty {
                        ContentUnavailableView("No cameras available", systemImage: "video.slash", description: Text("Connect or enroll a camera on your server."))
                    }
                    LazyVGrid(columns: Array(repeating: GridItem(.flexible(minimum: 0), spacing: 16, alignment: .top), count: count), spacing: 16) {
                        ForEach(model.cameras) { camera in
                            NavigationLink(value: camera.id) {
                                VStack(alignment: .leading, spacing: 12) {
                                    PreviewTile(camera: camera, enabled: scene == .active)
                                    ViewThatFits(in: .horizontal) {
                                        HStack {
                                            Text(camera.name).font(.headline).foregroundStyle(.primary).fixedSize(horizontal: true, vertical: false)
                                            Spacer(minLength: 8)
                                            StatusBadge(ready: camera.ready, connected: camera.connected)
                                        }
                                        VStack(alignment: .leading, spacing: 6) {
                                            Text(camera.name).font(.headline).foregroundStyle(.primary)
                                            StatusBadge(ready: camera.ready, connected: camera.connected)
                                        }
                                    }
                                    if let w = camera.width, let h = camera.height, camera.ready {
                                        Text("\(w) × \(h)").font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                                .padding(12)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 20))
                            }.buttonStyle(.plain)
                        }
                    }
                    Text("Live previews show recent frames, not a safety assessment.").font(.caption).foregroundStyle(.secondary)
                }
                .padding()
                .frame(maxWidth: 1200)
                .frame(maxWidth: .infinity)
            }
            .refreshable { await model.refresh() }
        }
        .navigationTitle("Cameras")
        .navigationDestination(for: String.self) { id in CameraDetail(id: id) }
    }
}

struct PreviewTile: View {
    @EnvironmentObject var model: MonitorModel
    let camera: Camera
    let enabled: Bool
    @State private var image: UIImage?
    @State private var fresh = false
    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 12).fill(Color.black.opacity(0.85))
            if let image, fresh, camera.ready {
                Image(uiImage: image).resizable().aspectRatio(contentMode: .fit)
            } else {
                VStack(spacing: 8) {
                    Image(systemName: camera.ready ? "video" : "video.slash").font(.title)
                    Text(camera.ready ? "Waiting for fresh preview" : "Stream unavailable").font(.caption)
                }.foregroundStyle(.white.opacity(0.7))
            }
        }.aspectRatio(16.0/9.0, contentMode: .fit).clipShape(RoundedRectangle(cornerRadius: 12))
            .task(id: "\(camera.id)-\(camera.ready)-\(enabled)-\(model.connection?.address ?? "")") {
                image = nil; fresh = false
                guard enabled, camera.ready, let api = model.api else { return }
                while !Task.isCancelled {
                    do {
                        let bytes = try await api.data(api.camera(camera.id, "live-frame"))
                        try Task.checkCancellation()
                        image = UIImage(data: bytes); fresh = image != nil
                    } catch { if !Task.isCancelled { image = nil; fresh = false } }
                    try? await Task.sleep(for: .milliseconds(900))
                }
            }
    }
}
