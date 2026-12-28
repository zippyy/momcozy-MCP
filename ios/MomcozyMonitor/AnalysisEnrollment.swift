import SwiftUI
import UniformTypeIdentifiers

struct AnalysisInfo: Decodable {
    let enabled: Bool
    let profiles: [AnalysisProfile]
    let latest: AnalysisResult?
}
struct AnalysisProfile: Decodable, Identifiable {
    let id: String
    let provider: String
    let model: String
    let vision: Bool
}
struct AnalysisResult: Decodable {
    let status: String
    let summary: String?
    let error: String?
    let timestamp: String?
    let personObservation: String?
}
struct AnalysisView: View {
    @EnvironmentObject var model: MonitorModel
    let id: String
    @State private var info: AnalysisInfo?
    @State private var profile = ""
    @State private var vision = false
    @State private var confirmation = false
    @State private var busy = false
    @State private var result: AnalysisResult?
    @State private var error: String?
    var body: some View {
        Form {
            if let info, info.enabled, !info.profiles.isEmpty {
                Section("Provider") {
                    Picker("Model", selection: $profile) {
                        ForEach(info.profiles) { p in Text(p.provider + " · " + p.model).tag(p.id) }
                    }
                    Toggle("Include camera snapshot", isOn: $vision)
                        .disabled(info.profiles.first(where: { $0.id == profile })?.vision != true)
                    Button("Analyze") { confirmation = true }.disabled(profile.isEmpty || busy)
                    if busy { ProgressView("Analyzing…") }
                }
                Section("Latest observation") {
                    if let result {
                        Text(result.summary ?? result.error ?? "No result")
                        if let observation = result.personObservation {
                            Text(observation.replacingOccurrences(of: "_", with: " ").capitalized).font(.caption)
                        }
                        Text(displayDate(result.timestamp)).font(.caption).foregroundStyle(.secondary)
                    } else { Text("No analysis yet").foregroundStyle(.secondary) }
                }
            } else { Text("Configure an inference provider on the server to use this feature.").foregroundStyle(.secondary) }
            if let error { Text(error).foregroundStyle(.secondary) }
            Section { Text("Remote inference may incur charges and sends detection metadata, or a camera image with your confirmation, to the configured provider. Results are not safety assessments.").font(.footnote) }
        }.navigationTitle("AI analysis")
            .task {
                guard let api = model.api else { return }
                do {
                    let value: AnalysisInfo = try await api.get(api.camera(id, "llm"))
                    info = value; profile = value.profiles.first?.id ?? ""; result = value.latest
                } catch { self.error = error.localizedDescription }
            }
            .onChange(of: profile) { _, _ in vision = false }
            .confirmationDialog(vision ? "Send a camera image to the selected provider?" : "Send detection metadata to the selected provider?", isPresented: $confirmation, titleVisibility: .visible) {
                Button("Send and analyze") { analyze() }
            }
    }
    private func analyze() {
        guard let api = model.api, !busy else { return }
        let selected = profile, sendImage = vision
        busy = true; error = nil
        Task {
            defer { busy = false }
            do {
                let data = try await api.data(api.camera(id, "llm"), method: "POST", payload: [
                    "profile": selected, "mode": sendImage ? "vision" : "metadata", "confirm_image": sendImage
                ])
                result = try api.decode(AnalysisResult.self, from: data)
            } catch { self.error = error.localizedDescription }
        }
    }
}

struct EnrollmentView: View {
    @EnvironmentObject var model: MonitorModel
    @State private var name = ""
    @State private var ip = ""
    @State private var route = "auto"
    @State private var interval = 5
    @State private var motion = true
    @State private var cry = true
    @State private var credentials: [String: String]?
    @State private var importing = false
    @State private var confirm = false
    @State private var busy = false
    @State private var message: String?
    var body: some View {
        Form {
            Section("Camera") {
                TextField("Camera alias", text: $name).textInputAutocapitalization(.never).autocorrectionDisabled()
                TextField("Camera private IP", text: $ip).keyboardType(.numbersAndPunctuation)
                Picker("Network", selection: $route) {
                    Text("Automatic").tag("auto"); Text("Direct LAN").tag("lan")
                    Text("Tailscale").tag("tailscale"); Text("ZeroTier").tag("zerotier")
                }
                Stepper("Detection every \(interval)s", value: $interval, in: 0...60, step: 5)
                Toggle("Motion detection", isOn: $motion)
                Toggle("Cry detection", isOn: $cry)
            }
            Section("Existing camera credentials") {
                Button(credentials == nil ? "Import credential JSON" : "Credential file loaded — replace") { importing = true }
                Text("Import your own BM04 credential file from Files. The four required fields are sent only to your configured MCP server, not stored by this app. This does not pair or reset the camera.").font(.footnote).foregroundStyle(.secondary)
                Button("Enroll camera") { confirm = true }
                    .disabled(credentials == nil || busy || !Connection.privateIPv4(ip) || name.range(of: "^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$",options:.regularExpression) == nil)
                if let message { Text(message).font(.footnote).foregroundStyle(.secondary) }
            }
        }.navigationTitle("Enroll camera")
            .fileImporter(isPresented: $importing, allowedContentTypes: [.json]) { result in
                do {
                    let url = try result.get()
                    let accessed = url.startAccessingSecurityScopedResource()
                    defer { if accessed { url.stopAccessingSecurityScopedResource() } }
                    let handle = try FileHandle(forReadingFrom: url)
                    defer { try? handle.close() }
                    guard let bytes = try handle.read(upToCount: 16385), bytes.count <= 16384,
                          let raw = try JSONSerialization.jsonObject(with: bytes) as? [String: Any]
                    else { throw ClientError.message("Invalid credential file") }
                    var fields: [String: String] = [:]
                    for key in ["device_id","local_key","p2p_password","uid"] {
                        guard let value = raw[key] as? String, !value.isEmpty, value.utf8.count <= 1024 else {
                            throw ClientError.message("Missing camera credential fields")
                        }
                        fields[key] = value
                    }
                    guard fields["local_key"]?.utf8.count == 16 else { throw ClientError.message("Local key must be 16 bytes") }
                    credentials = fields; message = "Credential file validated."
                } catch { credentials = nil; message = "Unable to import a valid camera credential JSON." }
            }
            .confirmationDialog("Enroll this camera on the configured server?", isPresented: $confirm, titleVisibility: .visible) {
                Button("Enroll camera") { enroll() }
            }
            .onDisappear { credentials = nil }
    }
    private func enroll() {
        guard let api = model.api, let fields = credentials, !busy else { return }
        let payload: [String: Any] = ["id":name,"ip":ip,"codec":"hevc","route":route,"detection_interval":interval,"motion":motion,"cry":cry,"credentials":fields]
        busy = true; message = nil
        Task {
            defer { busy = false }
            do {
                _ = try await api.data("/api/enrollment/add",method:"POST",payload:payload,admin:true)
                credentials = nil; message = "Camera enrolled. Check its route and wait for live media."
                await model.refresh()
            } catch { message = error.localizedDescription }
        }
    }
}
