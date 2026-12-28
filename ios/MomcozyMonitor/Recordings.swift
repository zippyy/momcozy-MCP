import SwiftUI
import AVKit

struct LibraryView: View {
    @EnvironmentObject var model: MonitorModel
    @Environment(\.scenePhase) private var scene
    @State private var selected = ""
    @State private var clips: [Clip] = []
    @State private var lapses: [Clip] = []
    @State private var clipError: String?
    @State private var lapseError: String?
    @State private var commandMessage: String?
    @State private var timelapse = false
    @State private var duration = 30
    @State private var interval = 15
    @State private var creating = false
    @State private var revision = 0
    var body: some View {
        List {
            Section {
                Picker("Camera", selection: $selected) {
                    Text("Select a camera").tag("")
                    ForEach(model.cameras) { Text($0.name).tag($0.id) }
                }
                Picker("Media", selection: $timelapse) {
                    Text("Clips").tag(false)
                    Text("Timelapses").tag(true)
                }.pickerStyle(.segmented)
            }
            if timelapse && model.connection?.isAdmin == true {
                Section("Create timelapse") {
                    Stepper("Duration: \(duration) min", value: $duration, in: 1...180)
                    Stepper("Interval: \(interval) sec", value: $interval, in: 5...300, step: 5)
                    Button("Start timelapse") { start() }.disabled(creating || selected.isEmpty || (duration * 60 + interval - 1) / interval > 1440)
                    if let commandMessage { Text(commandMessage).font(.footnote).foregroundStyle(.secondary) }
                }
            }
            Section(timelapse ? "Timelapses" : "Local recordings") {
                if let error = timelapse ? lapseError : clipError { Text(error).foregroundStyle(.secondary) }
                let items = timelapse ? lapses : clips
                if items.isEmpty { Text("No saved media").foregroundStyle(.secondary) }
                ForEach(items) { clip in
                    if clip.playable {
                        NavigationLink {
                            SavedPlayback(camera: selected, clip: clip, timelapse: timelapse)
                        } label: { row(clip) }
                    } else {
                        row(clip)
                        if timelapse && clip.state == "recording" && model.connection?.isAdmin == true {
                            Button("Finish timelapse") { finish(clip) }.disabled(creating)
                        }
                    }
                }
            }
        }.navigationTitle("Recordings")
            .onChange(of: model.cameras, initial: true) { _, list in
                if !list.contains(where: {$0.id == selected}) { selected = list.first?.id ?? "" }
            }
            .task(id: "\(selected)-\(scene)-\(revision)") {
                clips = []; lapses = []; clipError = nil; lapseError = nil
                guard !selected.isEmpty, let api = model.api, scene == .active else { return }
                let id = selected
                while !Task.isCancelled {
                    do {
                        let info: RecordingInfo = try await api.get(api.platform(id, "recordings"))
                        guard !Task.isCancelled, selected == id else { return }
                        clips = info.clips; clipError = nil
                    } catch { if !Task.isCancelled { clipError = error.localizedDescription } }
                    do {
                        let info: [Clip] = try await api.get(api.camera(id, "timelapses"))
                        guard !Task.isCancelled, selected == id else { return }
                        lapses = info; lapseError = nil
                    } catch { if !Task.isCancelled { lapseError = error.localizedDescription } }
                    try? await Task.sleep(for: .seconds(10))
                }
            }
    }
    func row(_ clip: Clip) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(clip.kind?.capitalized ?? "Timelapse").font(.headline)
            Text(displayDate(clip.startedAt)).font(.subheadline)
            HStack {
                if let state = clip.state { Text(state.capitalized) }
                if let bytes = clip.bytes { Text(ByteCountFormatter.string(fromByteCount: Int64(bytes), countStyle: .file)) }
                if let events = clip.events, !events.isEmpty { Text(events.joined(separator: ", ")) }
            }.font(.caption).foregroundStyle(.secondary)
        }.padding(.vertical, 4)
    }
    func start() {
        guard let api = model.api else { return }
        creating = true; commandMessage = nil
        let cam = selected, seconds = duration * 60, step = interval
        Task {
            defer { creating = false }
            do {
                _ = try await api.data(api.camera(cam, "timelapses"), method: "POST",
                    payload: ["duration_seconds": seconds, "interval_seconds": step, "fps": 15], admin: true)
                commandMessage = "Timelapse started on the server."
                revision += 1
            } catch { commandMessage = error.localizedDescription }
        }
    }
    func finish(_ clip: Clip) {
        guard let api = model.api else { return }
        creating = true; commandMessage = nil
        let cam = selected
        Task {
            defer { creating = false }
            do {
                _ = try await api.data(api.camera(cam, "timelapses/\(clip.id)/finish"), method: "POST", admin: true)
                commandMessage = "Timelapse finish requested."
                revision += 1
            } catch { commandMessage = error.localizedDescription }
        }
    }
}

struct SavedPlayback: View {
    @EnvironmentObject var model: MonitorModel
    let camera: String
    let clip: Clip
    let timelapse: Bool
    @State private var player: AVPlayer?
    @State private var error: String?
    @State private var file: URL?
    var body: some View {
        VStack(spacing: 16) {
            if let player {
                VideoPlayer(player: player).aspectRatio(16.0/9.0, contentMode: .fit)
            } else if let error {
                ContentUnavailableView("Playback unavailable", systemImage: "film", description: Text(error))
            } else {
                ProgressView("Downloading recording…")
            }
            Text(displayDate(clip.startedAt)).foregroundStyle(.secondary)
            Text("Temporary playback copy is removed when you leave this screen.").font(.caption).foregroundStyle(.secondary)
        }.padding().navigationTitle(timelapse ? "Timelapse" : "Recording")
            .task {
                guard let api = model.api else { return }
                let path = timelapse ? api.camera(camera, "timelapses/\(clip.id)/video") : api.platform(camera, "recordings/\(clip.id)/video")
                do {
                    let local = try await api.download(path)
                    if Task.isCancelled { try? FileManager.default.removeItem(at: local); return }
                    file = local
                    let p = AVPlayer(url: local); player = p; p.play()
                } catch { if !Task.isCancelled { self.error = error.localizedDescription } }
            }
            .onDisappear {
                player?.pause(); player = nil
                if let file { try? FileManager.default.removeItem(at: file) }
                file = nil
            }
    }
}
