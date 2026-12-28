import Foundation
import Security

struct Connection: Codable, Equatable {
    let address: String
    let token: String
    let adminToken: String
    var base: URL { URL(string: address)! }
    var isAdmin: Bool { !adminToken.isEmpty }

    static func validated(_ address: String, token: String, admin: String, allowHTTP: Bool) throws -> Connection {
        let cleaned = address.trimmingCharacters(in: .whitespacesAndNewlines)
        guard var c = URLComponents(string: cleaned), let scheme = c.scheme?.lowercased(),
              ["http", "https"].contains(scheme), let host = c.host, !host.isEmpty,
              c.user == nil, c.password == nil, c.query == nil, c.fragment == nil,
              c.path.isEmpty || c.path == "/", c.port.map({ (1...65535).contains($0) }) ?? true else {
            throw ClientError.message("Enter a server URL, including its port, with no path or credentials.")
        }
        if scheme == "http" {
            guard allowHTTP, privateIPv4(host) else {
                throw ClientError.message("HTTP requires an explicit opt-in and a private LAN or Tailscale IPv4 address. Otherwise use HTTPS.")
            }
        }
        let secret = token.trimmingCharacters(in: .whitespacesAndNewlines)
        let adminSecret = admin.trimmingCharacters(in: .whitespacesAndNewlines)
        let valid: (String) -> Bool = { $0.range(of: "^[A-Za-z0-9_-]{32,256}$", options: .regularExpression) != nil }
        guard valid(secret), adminSecret.isEmpty || valid(adminSecret) else {
            throw ClientError.message("Enter the server's API token; the admin token is optional.")
        }
        c.scheme = scheme
        c.path = ""
        guard let url = c.url else { throw ClientError.message("Invalid server URL.") }
        return Connection(address: url.absoluteString, token: secret, adminToken: adminSecret)
    }

    static func privateIPv4(_ host: String) -> Bool {
        let pieces = host.split(separator: ".", omittingEmptySubsequences: false)
        let n = pieces.compactMap { Int($0) }
        guard pieces.count == 4, n.count == 4, n.allSatisfy({ (0...255).contains($0) }),
              zip(pieces, n).allSatisfy({ String($0.1) == String($0.0) }) else { return false }
        return n[0] == 10 || (n[0] == 172 && (16...31).contains(n[1])) ||
            (n[0] == 192 && n[1] == 168) || (n[0] == 100 && (64...127).contains(n[1]))
    }
}

enum ClientError: LocalizedError {
    case message(String)
    case status(Int)
    var errorDescription: String? {
        switch self {
        case .message(let message): return message
        case .status(401): return "Invalid API token."
        case .status(403): return "Administrator access is required."
        case .status(404): return "Feature unavailable on this server. Check for a server update."
        case .status(421): return "The server rejected this host. Enable the VPN address or configure its allowed hosts."
        case .status(503): return "The camera or feature is temporarily unavailable."
        case .status(let n): return "Server returned HTTP \(n)."
        }
    }
}

enum Keychain {
    static let service = "lol.bennett.momcozymonitor.connection"
    static var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service, kSecAttrAccount as String: "server"]
    }
    static func load() -> Connection? {
        var q = query
        q[kSecReturnData as String] = true
        q[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data else { return nil }
        return try? JSONDecoder().decode(Connection.self, from: data)
    }
    static func save(_ connection: Connection) throws {
        let value = try JSONEncoder().encode(connection)
        var q = query
        q[kSecValueData as String] = value
        q[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        let status = SecItemAdd(q as CFDictionary, nil)
        if status == errSecDuplicateItem {
            guard SecItemUpdate(query as CFDictionary, [kSecValueData as String: value] as CFDictionary) == errSecSuccess
            else { throw ClientError.message("Could not update Keychain.") }
        } else if status != errSecSuccess { throw ClientError.message("Could not save to Keychain.") }
    }
    static func clear() throws {
        let status = SecItemDelete(query as CFDictionary)
        guard [errSecSuccess, errSecItemNotFound].contains(status) else {
            throw ClientError.message("Could not remove Keychain entry.")
        }
    }
}

final class NoRedirect: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

final class API: @unchecked Sendable {
    let connection: Connection
    private let session: URLSession
    init(_ connection: Connection) {
        self.connection = connection
        let config = URLSessionConfiguration.ephemeral
        config.urlCache = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.httpCookieStorage = nil
        config.timeoutIntervalForRequest = 12
        config.timeoutIntervalForResource = 600
        session = URLSession(configuration: config, delegate: NoRedirect(), delegateQueue: nil)
    }
    deinit { session.invalidateAndCancel() }

    func url(_ path: String) throws -> URL {
        guard path.hasPrefix("/api/"), !path.contains(".."), !path.contains("?"),
              !path.contains("#"), !path.contains("\\"),
              let url = URL(string: connection.address + path), url.host == connection.base.host
        else { throw ClientError.message("Invalid server path.") }
        return url
    }
    func call(_ path: String, method: String = "GET", payload: [String: Any]? = nil,
              admin: Bool = false, authenticated: Bool = true) throws -> URLRequest {
        var req = URLRequest(url: try url(path))
        req.httpMethod = method
        if path.hasSuffix("/llm") && method == "POST" { req.timeoutInterval = 90 }
        req.cachePolicy = .reloadIgnoringLocalCacheData
        if authenticated { req.setValue("Bearer " + connection.token, forHTTPHeaderField: "Authorization") }
        if admin {
            guard connection.isAdmin else { throw ClientError.status(403) }
            req.setValue(connection.adminToken, forHTTPHeaderField: "X-Momcozy-VPN-Admin")
        }
        if let payload {
            req.httpBody = try JSONSerialization.data(withJSONObject: payload)
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        return req
    }
    func validate(_ response: URLResponse) throws {
        guard let r = response as? HTTPURLResponse else { throw ClientError.message("Invalid server response.") }
        guard (200...299).contains(r.statusCode) else { throw ClientError.status(r.statusCode) }
    }
    func data(_ path: String, method: String = "GET", payload: [String: Any]? = nil,
              admin: Bool = false, authenticated: Bool = true) async throws -> Data {
        let (data, response) = try await session.data(for: call(path, method: method, payload: payload, admin: admin, authenticated: authenticated))
        try validate(response)
        return data
    }
    func get<T: Decodable>(_ path: String, as type: T.Type = T.self) async throws -> T {
        try decode(T.self, from: await data(path))
    }
    func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(type, from: data)
    }
    func camera(_ id: String, _ action: String) -> String { "/api/cameras/\(id)/\(action)" }
    func platform(_ id: String, _ action: String) -> String { "/api/platform/cameras/\(id)/\(action)" }

    func openLive(_ id: String, audio: Bool) async throws -> LiveTicket {
        let result = try await data("/api/mobile/live/\(id)", method: "POST", payload: ["audio": audio])
        let ticket = try decode(LiveTicket.self, from: result)
        guard ticket.ticket.range(of: "^[a-f0-9]{64}$", options: .regularExpression) != nil,
              ticket.path == "/api/mobile/hls/\(ticket.ticket)/index.m3u8" else {
            throw ClientError.message("Invalid live session.")
        }
        return ticket
    }
    func closeLive(_ ticket: LiveTicket) async {
        _ = try? await data("/api/mobile/live/\(ticket.ticket)", method: "DELETE")
    }

    func download(_ path: String) async throws -> URL {
        let (tmp, response) = try await session.download(for: call(path))
        defer { try? FileManager.default.removeItem(at: tmp) }
        try validate(response)
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("MomcozyPrivatePlayback", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true,
                                                attributes: [.protectionKey: FileProtectionType.complete])
        let target = dir.appendingPathComponent(UUID().uuidString + ".mp4")
        try FileManager.default.moveItem(at: tmp, to: target)
        do {
            try FileManager.default.setAttributes([.protectionKey: FileProtectionType.complete], ofItemAtPath: target.path)
        } catch {
            try? FileManager.default.removeItem(at: target)
            throw error
        }
        return target
    }
}

struct LiveTicket: Decodable {
    let ticket: String
    let path: String
}

struct Camera: Decodable, Identifiable, Equatable {
    let cameraId: String
    let label: String?
    let connected: Bool
    let ready: Bool
    let audioReady: Bool?
    let state: String
    let width: Int?
    let height: Int?
    let fps: Int?
    var id: String { cameraId }
    var name: String { label ?? cameraId }
}
struct ActivityEvent: Decodable, Identifiable {
    let cameraId: String?
    let kind: String
    let active: Bool?
    let score: Double?
    let status: String?
    let timestamp: String?
    var id: String { "\(cameraId ?? "")-\(kind)-\(timestamp ?? "")-\(String(describing: active))" }
    var eventName: String { kind == "cry" ? "Crying" : kind.capitalized }
}
struct Temperature: Decodable, Identifiable {
    let celsius: Double
    let fahrenheit: Double
    let retrievedAt: String
    var id: String { retrievedAt }
}
struct Telemetry: Decodable {
    let configured: Bool
    let temperature: Temperature?
    let ptz: [String]?
    let nightVision: [String]?
    let error: String?
}
struct Clip: Decodable, Identifiable {
    let id: String
    let kind: String?
    let state: String?
    let startedAt: String?
    let endedAt: String?
    let bytes: Int?
    let events: [String]?
    var playable: Bool { state == nil || state == "complete" }
}
struct RecordingInfo: Decodable { let clips: [Clip] }
struct RouteResult: Decodable {
    let destination: String
    let source: String?
    let interface: String?
    let network: String?
    let tcp6668: Bool
    enum CodingKeys: String, CodingKey { case destination, source, interface, network; case tcp6668 = "tcp_6668" }
    // The decoder converts snake case; numeric components remain underscores or may be collapsed.
    init(from decoder: Decoder) throws {
        struct Key: CodingKey {
            let stringValue: String
            let intValue: Int? = nil
            init?(stringValue: String) { self.stringValue = stringValue }
            init?(intValue: Int) { return nil }
        }
        let c = try decoder.container(keyedBy: Key.self)
        destination = try c.decode(String.self, forKey: Key(stringValue: "destination")!)
        source = try c.decodeIfPresent(String.self, forKey: Key(stringValue: "source")!)
        interface = try c.decodeIfPresent(String.self, forKey: Key(stringValue: "interface")!)
        network = try c.decodeIfPresent(String.self, forKey: Key(stringValue: "network")!)
        tcp6668 = (try? c.decode(Bool.self, forKey: Key(stringValue: "tcp6668")!)) ??
            (try? c.decode(Bool.self, forKey: Key(stringValue: "tcp_6668")!)) ?? false
    }
}
func displayDate(_ raw: String?) -> String {
    guard let raw else { return "Time unavailable" }
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    let date = f.date(from: raw) ?? ISO8601DateFormatter().date(from: raw)
    return date?.formatted(date: .abbreviated, time: .shortened) ?? raw
}
