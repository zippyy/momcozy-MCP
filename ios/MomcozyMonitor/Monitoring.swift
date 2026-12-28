import SwiftUI
import AVKit
import AVFoundation
import Charts

// Use real available content width, not a device name, orientation or model ID.
enum MonitorLayout {
    static func cameraColumnCount(width: CGFloat, accessibility: Bool, cameraCount: Int) -> Int {
        guard !accessibility else { return 1 }
        // Allow two 244-point tiles after horizontal padding and spacing.
        let columns = width >= 820 ? 3 : width >= 536 ? 2 : 1
        return max(1, min(columns, cameraCount))
    }
    static func usesTwoColumns(width: CGFloat, accessibility: Bool) -> Bool {
        width >= 640 && !accessibility
    }
}

struct CameraDetail: View {
    @EnvironmentObject var model: MonitorModel
    let id: String
    @State private var selectedAudio = false
    @State private var playing = false
    @State private var telemetry: Telemetry?
    @State private var activity: [ActivityEvent] = []
    @State private var message: String?
    @State private var commandBusy = false
    @State private var route: RouteResult?
    @State private var routeMode = "auto"
    @State private var confirmRoute = false
    @Environment(\.scenePhase) private var scene
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    private var camera: Camera? { model.cameras.first { $0.id == id } }

    var body: some View {
        GeometryReader { geometry in
            let wide = MonitorLayout.usesTwoColumns(width: geometry.size.width, accessibility: dynamicTypeSize.isAccessibilitySize)
            // AnyLayout preserves child identity (including the active player)
            // when the available width changes.
            let layout = wide
                ? AnyLayout(HStackLayout(alignment: .top, spacing: 20))
                : AnyLayout(VStackLayout(alignment: .leading, spacing: 20))
            ScrollView {
                if let camera {
                    layout {
                        VStack(alignment: .leading, spacing: 16) {
                            HStack {
                                StatusBadge(ready: camera.ready, connected: camera.connected)
                                Spacer()
                                if camera.audioReady == true {
                                    Label("Audio available", systemImage: "waveform").font(.caption).foregroundStyle(.secondary)
                                }
                            }
                            if playing {
                                NativeLive(id: id, audio: selectedAudio)
                                    .aspectRatio(16.0/9.0, contentMode: .fit)
                                    .clipShape(RoundedRectangle(cornerRadius: 16))
                            } else {
                                PreviewTile(camera: camera, enabled: scene == .active)
                            }
                            ViewThatFits(in: .horizontal) {
                                HStack { playbackButton(camera); audioButton(camera) }
                                VStack(alignment: .leading, spacing: 10) { playbackButton(camera); audioButton(camera) }
                            }
                            if playing {
                                Text("Native player • Standard HLS buffering adds several seconds of delay.").font(.caption).foregroundStyle(.secondary)
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        VStack(alignment: .leading, spacing: 16) {
                            GroupBox("Detection status") {
                                if activity.isEmpty { Text("No current activity data").foregroundStyle(.secondary) }
                                else {
                                    ForEach(activity) { event in
                                        ActivityRow(event: event, showTime: false)
                                    }
                                }
                            }
                            NavigationLink { AnalysisView(id: id) } label: { Label("AI analysis", systemImage: "sparkles") }
                                .buttonStyle(.bordered)
                            GroupBox("Room temperature") {
                                if let reading = telemetry?.temperature {
                                    VStack(alignment: .leading, spacing: 6) {
                                        Text("\(reading.fahrenheit, specifier: "%.1f")°F")
                                            .font(.system(size: 42, weight: .semibold, design: .rounded))
                                        Text("\(reading.celsius, specifier: "%.1f")°C · Retrieved \(displayDate(reading.retrievedAt))")
                                            .font(.footnote).foregroundStyle(.secondary)
                                        NavigationLink("Temperature history") { TemperatureHistory(id: id) }
                                    }.frame(maxWidth: .infinity, alignment: .leading)
                                } else {
                                    Text(telemetry?.error ?? "Temperature unavailable").font(.subheadline).foregroundStyle(.secondary)
                                }
                            }
                            if let telemetry, model.connection?.isAdmin == true,
                               !(telemetry.ptz ?? []).isEmpty || !(telemetry.nightVision ?? []).isEmpty {
                                GroupBox("Camera controls") {
                                    if let dirs = telemetry.ptz, !dirs.isEmpty {
                                        VStack(spacing: 8) {
                                            direction("up", supported: dirs)
                                            HStack { direction("left", supported: dirs); Image(systemName: "video").frame(width: 48); direction("right", supported: dirs) }
                                            direction("down", supported: dirs)
                                        }.frame(maxWidth: .infinity)
                                        Text("Short movement pulses. Cloud acknowledgement does not confirm physical movement.").font(.caption).foregroundStyle(.secondary)
                                    }
                                    if let modes = telemetry.nightVision, !modes.isEmpty {
                                        Menu("Night vision") {
                                            ForEach(modes, id: \.self) { mode in
                                                Button(mode.capitalized) { control("night_vision", mode) }
                                            }
                                        }.disabled(commandBusy)
                                    }
                                }
                            }
                            GroupBox("Camera route") {
                                VStack(alignment: .leading, spacing: 12) {
                                    Button("Test current route") { testRoute() }.buttonStyle(.bordered).disabled(commandBusy)
                                    if let route {
                                        Text("\(route.destination) via \(route.interface ?? "unknown")")
                                        Text("TCP 6668: \(route.tcp6668 ? "reachable" : "unreachable") · UDP media not tested")
                                            .font(.caption).foregroundStyle(.secondary)
                                    }
                                    if model.connection?.isAdmin == true {
                                        Picker("Preferred network", selection: $routeMode) {
                                            Text("Automatic").tag("auto")
                                            Text("Direct LAN").tag("lan")
                                            Text("Tailscale").tag("tailscale")
                                            Text("ZeroTier").tag("zerotier")
                                        }.pickerStyle(.menu)
                                        Button("Apply camera route") { confirmRoute = true }
                                            .buttonStyle(.bordered).disabled(commandBusy)
                                    }
                                }.frame(maxWidth: .infinity, alignment: .leading)
                            }
                            if let message { Text(message).font(.footnote).foregroundStyle(.secondary) }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .padding()
                } else {
                    ContentUnavailableView("Camera unavailable", systemImage: "video.slash")
                        .padding()
                }
            }
        }
        .navigationTitle(camera?.name ?? "Camera")
        .navigationBarTitleDisplayMode(.inline)
        .task(id: "\(id)-\(scene)-\(model.connection?.address ?? "")") {
            guard scene == .active, let api = model.api else { return }
            while !Task.isCancelled {
                let t: Telemetry? = try? await api.get(api.platform(id, "telemetry"))
                let a: [ActivityEvent]? = try? await api.get(api.camera(id, "activity"))
                guard !Task.isCancelled else { return }
                telemetry = t; activity = a ?? []
                try? await Task.sleep(for: .seconds(5))
            }
        }
        .onChange(of: scene) { _, newValue in
            if newValue != .active { playing = false }
        }
        .confirmationDialog("Change this camera's route?", isPresented: $confirmRoute, titleVisibility: .visible) {
            Button("Apply route") {
                runCommand { api in
                    _ = try await api.data("/api/vpn/camera-route", method: "POST",
                                           payload: ["camera_id": id, "mode": routeMode], admin: true)
                    return "Route saved. Allow time for the camera to reconnect."
                }
            }
        }
    }

    private func playbackButton(_ camera: Camera) -> some View {
        Button {
            playing.toggle()
        } label: {
            Label(playing ? "Stop live" : "Full-quality live", systemImage: playing ? "stop.fill" : "play.fill")
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity)
        }.buttonStyle(.borderedProminent).disabled(!camera.ready && !playing)
    }

    private func audioButton(_ camera: Camera) -> some View {
        Toggle(isOn: $selectedAudio) {
            Label("Audio", systemImage: selectedAudio ? "speaker.wave.2.fill" : "speaker.slash")
        }.toggleStyle(.button).disabled(camera.audioReady != true || playing)
    }

    @ViewBuilder func direction(_ dir: String, supported: [String]) -> some View {
        Button {
            control("ptz", dir)
        } label: {
            Image(systemName: "chevron." + dir).frame(width: 44, height: 44)
        }.buttonStyle(.bordered).disabled(commandBusy || !supported.contains(dir))
            .accessibilityLabel("Move \(dir)")
    }
    func runCommand(_ work: @escaping (API) async throws -> String) {
        guard let api = model.api, !commandBusy else { return }
        commandBusy = true; message = nil
        Task {
            defer { commandBusy = false }
            do { message = try await work(api) }
            catch { message = error.localizedDescription }
        }
    }
    func control(_ action: String, _ value: String) {
        runCommand { api in
            _ = try await api.data(api.platform(id, "control"), method: "POST",
                                   payload: ["action": action, "value": value], admin: true)
            return "Command acknowledged by server. Check the camera itself."
        }
    }
    func testRoute() {
        runCommand { api in
            let result = try await api.data("/api/vpn/route", method: "POST", payload: ["camera_id": id])
            route = try api.decode(RouteResult.self, from: result)
            return "Route test complete."
        }
    }
}

struct NativeLive: View {
    @EnvironmentObject var model: MonitorModel
    @State private var player: AVPlayer?
    @State private var status = "Starting stream…"
    @State private var retry = 0
    let id: String
    let audio: Bool
    var body: some View {
        ZStack {
            Color.black
            if let player {
                VideoPlayer(player: player)
            } else {
                VStack(spacing: 12) {
                    ProgressView().tint(.white)
                    Text(status).font(.caption).multilineTextAlignment(.center)
                    Button("Retry") { retry += 1 }.buttonStyle(.bordered)
                }.padding().foregroundStyle(.white)
            }
            if player != nil && !status.isEmpty {
                VStack { Spacer(); Text(status).font(.caption).padding(8).background(.regularMaterial, in: Capsule()) }
            }
        }
        .task(id: "\(id)-\(audio)-\(retry)") {
            guard let api = model.api else { return }
            var ticket: LiveTicket?
            var owned: AVPlayer?
            status = "Preparing live stream…"
            player = nil
            defer {
                owned?.pause()
                if let owned, player === owned { player = nil }
                if let ticket { Task { await api.closeLive(ticket) } }
            }
            do {
                let lease = try await api.openLive(id, audio: audio)
                ticket = lease
                // Wait until FFmpeg publishes a complete playlist instead of
                // asking AVPlayer to open a not-yet-created manifest.
                var ready = false
                for _ in 0..<35 {
                    try Task.checkCancellation()
                    if let data = try? await api.data(lease.path, authenticated: false),
                       let text = String(data: data, encoding: .utf8), text.contains("#EXTINF:") {
                        ready = true; break
                    }
                    try await Task.sleep(for: .seconds(1))
                }
                guard ready else { throw ClientError.message("No playable video yet. Check camera connectivity and retry.") }
                try Task.checkCancellation()
                if audio {
                    try AVAudioSession.sharedInstance().setCategory(.playback, mode: .moviePlayback)
                    try AVAudioSession.sharedInstance().setActive(true)
                }
                let p = AVPlayer(url: try api.url(lease.path))
                p.automaticallyWaitsToMinimizeStalling = true
                p.isMuted = !audio
                owned = p; player = p
                p.play()
                var stalled = 0
                while !Task.isCancelled {
                    if p.currentItem?.status == .failed {
                        throw ClientError.message("Live stream stopped. Retry to reconnect.")
                    }
                    if p.timeControlStatus == .waitingToPlayAtSpecifiedRate {
                        stalled += 1; status = "Buffering…"
                    } else { stalled = 0; status = "" }
                    if stalled > 25 { throw ClientError.message("Live stream stalled. Retry to reconnect.") }
                    try await Task.sleep(for: .seconds(1))
                }
            } catch is CancellationError {
                // View disappeared or the audio mode changed.
            } catch {
                if !Task.isCancelled { status = error.localizedDescription }
            }
        }
    }
}

struct TemperatureHistory: View {
    @EnvironmentObject var model: MonitorModel
    let id: String
    @State private var readings: [Temperature] = []
    @State private var error: String?
    var body: some View {
        List {
            if let error { Text(error).foregroundStyle(.secondary) }
            if readings.isEmpty { Text("No verified temperature history.") }
            else {
                Chart(Array(readings.prefix(72).reversed())) { reading in
                    LineMark(x: .value("Reading", displayDate(reading.retrievedAt)),
                             y: .value("Temperature °F", reading.fahrenheit))
                    PointMark(x: .value("Reading", displayDate(reading.retrievedAt)),
                              y: .value("Temperature °F", reading.fahrenheit))
                }.chartXAxis(.hidden).frame(height: 180)
                ForEach(readings) { r in
                    HStack {
                        Text(displayDate(r.retrievedAt)).font(.subheadline)
                        Spacer()
                        Text("\(r.fahrenheit, specifier: "%.1f")°F").monospacedDigit()
                    }
                }
            }
        }.navigationTitle("Temperature history")
            .task {
                guard let api = model.api else { return }
                do { readings = try await api.get(api.platform(id, "temperature-history")) }
                catch { self.error = error.localizedDescription }
            }
    }
}

struct ActivityRow: View {
    let event: ActivityEvent
    let showTime: Bool
    var icon: String {
        switch event.kind { case "cry": return "waveform"; case "motion": return "figure.walk.motion"; case "person": return "person.fill"; default: return "bell" }
    }
    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: icon).font(.title3).foregroundStyle(event.active == true ? Color.orange : Color.secondary)
                .frame(width: 28)
            VStack(alignment: .leading, spacing: 3) {
                Text(event.eventName).font(.subheadline.weight(.semibold))
                if showTime { Text(displayDate(event.timestamp)).font(.caption).foregroundStyle(.secondary) }
            }
            Spacer()
            VStack(alignment: .trailing) {
                Text(event.active == true ? "Detected" : event.active == false ? "Not detected" : (event.status ?? "Unavailable").replacingOccurrences(of: "_", with: " ").capitalized)
                    .font(.caption.weight(.medium))
                if let score = event.score { Text(score, format: .percent.precision(.fractionLength(0))).font(.caption2).foregroundStyle(.secondary) }
            }
        }.padding(.vertical, 5)
    }
}

struct ActivityView: View {
    @EnvironmentObject var model: MonitorModel
    @Environment(\.scenePhase) private var scene
    @State private var selected = ""
    @State private var events: [ActivityEvent] = []
    @State private var error: String?
    var body: some View {
        List {
            Section {
                Picker("Camera", selection: $selected) {
                    Text("Select a camera").tag("")
                    ForEach(model.cameras) { Text($0.name).tag($0.id) }
                }
            }
            Section("Recent activity") {
                if let error { Text(error).foregroundStyle(.secondary) }
                if events.isEmpty { Text("No activity events reported.").foregroundStyle(.secondary) }
                ForEach(Array(events.enumerated()), id: \.offset) { _, event in ActivityRow(event: event, showTime: true) }
            }
            Section { Text("Detections are supplemental and may miss events.").font(.footnote).foregroundStyle(.secondary) }
        }.navigationTitle("Activity")
            .onChange(of: model.cameras, initial: true) { _, list in
                if !list.contains(where: {$0.id == selected}) { selected = list.first?.id ?? "" }
            }
            .task(id: "\(selected)-\(scene)") {
                events = []; error = nil
                guard !selected.isEmpty, let api = model.api, scene == .active else { return }
                let id = selected
                while !Task.isCancelled {
                    do {
                        let result: [ActivityEvent] = try await api.get(api.camera(id, "events"))
                        guard !Task.isCancelled, selected == id else { return }
                        events = result; error = nil
                    } catch { if !Task.isCancelled { self.error = error.localizedDescription; events = [] } }
                    try? await Task.sleep(for: .seconds(6))
                }
            }
    }
}
