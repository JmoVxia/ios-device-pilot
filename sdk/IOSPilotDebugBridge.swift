// IOSPilotDebugBridge.swift
// Drop-in, zero-dependency, #if DEBUG-only local route & state bridge for any iOS app.
// Enables 20x-100x faster QA setup by jumping directly to deep screens and reading app state
// over USB port forwarding (default port 9200) — completely compiled out in Release builds.

#if DEBUG
import Foundation
import Network

public final class IOSPilotDebugBridge {
    public static let shared = IOSPilotDebugBridge()

    public typealias RouteHandler = (_ route: String, _ params: [String: Any]) async throws -> [String: Any]
    public typealias StateProvider = () async -> [String: Any]
    public typealias ResetHandler = (_ scope: String) async throws -> [String: Any]
    public typealias SeedHandler = (_ payload: [String: Any]) async throws -> [String: Any]

    private var listener: NWListener?
    private let queue = DispatchQueue(label: "ios.pilot.debug.bridge")

    public var onRoute: RouteHandler?
    public var onState: StateProvider?
    public var onReset: ResetHandler?
    public var onSeed: SeedHandler?

    private init() {}

    /// Call once inside AppDelegate / SwiftUI App init under `#if DEBUG`.
    public func start(port: UInt16 = 9200) {
        guard listener == nil, let nwPort = NWEndpoint.Port(rawValue: port) else { return }
        do {
            let params = NWParameters.tcp
            params.requiredLocalEndpoint = NWEndpoint.hostPort(host: .ipv4(.loopback), port: nwPort)
            let server = try NWListener(using: params)
            server.newConnectionHandler = { [weak self] conn in
                self?.handle(connection: conn)
            }
            server.start(queue: queue)
            self.listener = server
        } catch {
            print("[IOSPilotDebugBridge] Failed to listen on 127.0.0.1:\(port): \(error)")
        }
    }

    public func stop() {
        listener?.cancel()
        listener = nil
    }

    private func handle(connection: NWConnection) {
        connection.start(queue: queue)
        connection.receive(minimumIncompleteLength: 1, maximumLength: 512 * 1024) { [weak self] data, _, _, error in
            guard let self, let data, error == nil, let raw = String(data: data, encoding: .utf8) else {
                connection.cancel()
                return
            }
            Task {
                let (status, payload) = await self.dispatch(rawHTTP: raw)
                self.sendJSON(connection: connection, status: status, payload: payload)
            }
        }
    }

    private func dispatch(rawHTTP: String) async -> (Int, [String: Any]) {
        let parts = rawHTTP.components(separatedBy: "\r\n\r\n")
        let headerLines = (parts.first ?? "").components(separatedBy: "\r\n")
        let reqLine = (headerLines.first ?? "").split(separator: " ")
        guard reqLine.count >= 2 else { return (400, ["error": "Malformed HTTP request"]) }
        let method = String(reqLine[0])
        let path = String(reqLine[1])
        let bodyStr = parts.count > 1 ? parts[1] : ""
        let bodyJSON = (try? JSONSerialization.jsonObject(with: Data(bodyStr.utf8)) as? [String: Any]) ?? [:]

        do {
            switch (method, path) {
            case ("GET", "/__qa/health"):
                return (200, ["ok": true, "bridge": "ios-device-pilot", "version": "0.4.0"])
            case ("GET", "/__qa/state"):
                let state = await onState?() ?? [:]
                return (200, ["ok": true, "state": state])
            case ("POST", "/__qa/route"):
                guard let route = bodyJSON["route"] as? String else {
                    return (400, ["error": "Missing 'route'"])
                }
                let params = bodyJSON["params"] as? [String: Any] ?? [:]
                let res = try await onRoute?(route, params) ?? ["routed": route]
                return (200, ["ok": true, "result": res])
            case ("POST", "/__qa/reset"):
                let scope = bodyJSON["scope"] as? String ?? "all"
                let res = try await onReset?(scope) ?? ["reset": scope]
                return (200, ["ok": true, "result": res])
            case ("POST", "/__qa/seed"):
                let res = try await onSeed?(bodyJSON) ?? ["seeded": true]
                return (200, ["ok": true, "result": res])
            default:
                return (404, ["error": "Unknown route \(method) \(path)"])
            }
        } catch {
            return (500, ["error": String(describing: error)])
        }
    }

    private func sendJSON(connection: NWConnection, status: Int, payload: [String: Any]) {
        let body = (try? JSONSerialization.data(withJSONObject: payload)) ?? Data("{}".utf8)
        let header = "HTTP/1.1 \(status) OK\r\nContent-Type: application/json\r\nContent-Length: \(body.count)\r\nConnection: close\r\n\r\n"
        var response = Data(header.utf8)
        response.append(body)
        connection.send(content: response, completion: .contentProcessed { _ in
            connection.cancel()
        })
    }
}
#endif
