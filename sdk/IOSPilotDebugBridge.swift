// IOSPilotDebugBridge.swift
// Drop-in, zero-dependency, #if DEBUG-only local route & state bridge for any iOS app.
// Enables 20x-100x faster QA setup by jumping directly to deep screens and reading app state
// over USB port forwarding (default port 9200) — completely compiled out in Release builds.

#if DEBUG
import Compression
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
            case ("POST", "/__qa/pull-file"):
                guard let rel = bodyJSON["path"] as? String else {
                    return (400, ["error": "Missing 'path'"])
                }
                return try pullSandboxFileSmart(relativePath: rel)
            default:
                return (404, ["error": "Unknown route \(method) \(path)"])
            }
        } catch {
            return (500, ["error": String(describing: error)])
        }
    }

    /// Smart lossless compression: zlib-compresses compressible text/JSON/log files,
    /// sends already-compressed media (.mp4/.zip/.jpg/.png/.heic) raw with zero CPU waste.
    private func pullSandboxFileSmart(relativePath: String) throws -> (Int, [String: Any]) {
        let trimmed = relativePath.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard !trimmed.isEmpty, !trimmed.contains("..") else {
            return (400, ["error": "Invalid relative sandbox path"])
        }
        let containerURL = URL(fileURLWithPath: NSHomeDirectory(), isDirectory: true)
        let targetURL = containerURL.appendingPathComponent(trimmed).standardizedFileURL
        guard targetURL.path.hasPrefix(containerURL.standardizedFileURL.path + "/") else {
            return (403, ["error": "Path escapes sandbox container"])
        }
        let raw = try Data(contentsOf: targetURL)
        let ext = targetURL.pathExtension.lowercased()
        let compressible: Set<String> = ["json", "log", "txt", "plist", "xml", "csv", "tsv", "html", "js", "css", "md"]
        var codec = "raw"
        var wire = raw
        if compressible.contains(ext), raw.count >= 512, let compressed = zlibCompress(raw), compressed.count < raw.count {
            codec = "zlib"
            wire = compressed
        }
        return (200, [
            "ok": true,
            "codec": codec,
            "raw_bytes": raw.count,
            "wire_bytes": wire.count,
            "data_b64": wire.base64EncodedString(),
        ])
    }

    private func zlibCompress(_ input: Data) -> Data? {
        let dstSize = max(input.count + 128, 1024)
        var dst = Data(count: dstSize)
        let outCount: Int = input.withUnsafeBytes { srcBuf in
            dst.withUnsafeMutableBytes { dstBuf in
                guard let srcPtr = srcBuf.baseAddress?.assumingMemoryBound(to: UInt8.self),
                      let dstPtr = dstBuf.baseAddress?.assumingMemoryBound(to: UInt8.self) else {
                    return 0
                }
                return compression_encode_buffer(dstPtr, dstSize, srcPtr, input.count, nil, COMPRESSION_ZLIB)
            }
        }
        guard outCount > 0 else { return nil }
        dst.count = outCount
        return dst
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
