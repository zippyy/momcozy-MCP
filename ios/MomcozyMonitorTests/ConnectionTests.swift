import XCTest
@testable import MomcozyMonitor

final class ConnectionTests: XCTestCase {
    let key = String(repeating: "a", count: 32)
    func testAdaptiveCameraLayout() {
        XCTAssertFalse(MonitorLayout.usesTwoColumns(width: 390, accessibility: false))
        XCTAssertFalse(MonitorLayout.usesTwoColumns(width: 639, accessibility: false))
        XCTAssertTrue(MonitorLayout.usesTwoColumns(width: 640, accessibility: false))
        XCTAssertTrue(MonitorLayout.usesTwoColumns(width: 1024, accessibility: false))
        XCTAssertFalse(MonitorLayout.usesTwoColumns(width: 1024, accessibility: true))
    }
    func testAdaptiveCameraGrid() {
        XCTAssertEqual(MonitorLayout.cameraColumnCount(width: 390, accessibility: false, cameraCount: 2), 1)
        XCTAssertEqual(MonitorLayout.cameraColumnCount(width: 535, accessibility: false, cameraCount: 2), 1)
        XCTAssertEqual(MonitorLayout.cameraColumnCount(width: 536, accessibility: false, cameraCount: 2), 2)
        XCTAssertEqual(MonitorLayout.cameraColumnCount(width: 650, accessibility: false, cameraCount: 2), 2)
        XCTAssertEqual(MonitorLayout.cameraColumnCount(width: 1000, accessibility: false, cameraCount: 2), 2)
        XCTAssertEqual(MonitorLayout.cameraColumnCount(width: 1000, accessibility: false, cameraCount: 6), 3)
        XCTAssertEqual(MonitorLayout.cameraColumnCount(width: 1000, accessibility: true, cameraCount: 2), 1)
        XCTAssertEqual(MonitorLayout.cameraColumnCount(width: 1000, accessibility: false, cameraCount: 0), 1)
    }
    func testPrivateHTTP() throws {
        let c = try Connection.validated("http://100.111.137.66:8080/", token: key, admin: "", allowHTTP: true)
        XCTAssertEqual(c.address, "http://100.111.137.66:8080")
        XCTAssertThrowsError(try Connection.validated("http://100.111.137.66:8080", token: key, admin: "", allowHTTP: false))
        XCTAssertThrowsError(try Connection.validated("http://8.8.8.8:8080", token: key, admin: "", allowHTTP: true))
        XCTAssertFalse(Connection.privateIPv4("100.128.0.1"))
    }
    func testURLValidation() throws {
        XCTAssertThrowsError(try Connection.validated("https://a.example@b.example", token: key, admin: "", allowHTTP: false))
        XCTAssertThrowsError(try Connection.validated("https://b.example/api", token: key, admin: "", allowHTTP: false))
        XCTAssertThrowsError(try Connection.validated("https://b.example?token=x", token: key, admin: "", allowHTTP: false))
        let c = try Connection.validated("https://monitor.example", token: key, admin: key, allowHTTP: false)
        let api = API(c)
        let req = try api.call("/api/cameras", admin: true)
        XCTAssertEqual(req.value(forHTTPHeaderField: "Authorization"), "Bearer " + key)
        XCTAssertEqual(req.value(forHTTPHeaderField: "X-Momcozy-VPN-Admin"), key)
        let media = try api.call("/api/mobile/hls/abc/index.m3u8", authenticated: false)
        XCTAssertNil(media.value(forHTTPHeaderField: "Authorization"))
        XCTAssertThrowsError(try api.url("/api/../other"))
    }
    func testServerResponse() throws {
        let api = API(try Connection.validated("https://monitor.example", token: key, admin: "", allowHTTP: false))
        let data = Data(#"[{"camera_id":"nursery","connected":true,"ready":true,"audio_ready":true,"state":"streaming","label":"Nursery"}]"#.utf8)
        let result = try api.decode([Camera].self, from: data)
        XCTAssertEqual(result.first?.id, "nursery")
        XCTAssertEqual(result.first?.audioReady, true)
        let r = try api.decode(RouteResult.self, from: Data(#"{"destination":"192.168.0.148","tcp_6668":true,"interface":"eth0"}"#.utf8))
        XCTAssertTrue(r.tcp6668)
    }
}
