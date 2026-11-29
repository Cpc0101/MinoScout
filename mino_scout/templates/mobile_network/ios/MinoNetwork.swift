import Foundation
import CryptoKit

public enum MinoNetworkError: Error {
    case testBuildRequired, identityInvalid, controlInvalid, offline, cancelled
}

/// The app keeps its own URLSession and authentication delegate. Hooks run on its delegate queue.
public final class MinoNetwork: @unchecked Sendable {
    fileprivate struct Settings {
        var id = "", session = "", challenge = ""
        var lease = -1, deadline: UInt64 = 0
        var active = false, offline = false
        var latency = 0, download = 0, upload = 0
        var fields: [String] = []
        var conditions: [String: Any] {
            ["offline": active && offline, "latency_ms": active ? latency : 0,
             "download_bps": active ? download : 0, "upload_bps": active ? upload : 0]
        }
    }
    private let root: URL
    private let applicationID: String
    private let build: String
    private let generation = UUID().uuidString
    private var ignoredID = "", ignoredLease = -1
    private let lock = NSRecursiveLock()
    private var settings = Settings()
    private var events: [Data] = []
    private var eventBytes = 0, sequence = 0
    private var error = ""
    private var timer: DispatchSourceTimer?
    private var closed = false
    private static let bodyLimit = 131072
    private static func now() -> UInt64 { DispatchTime.now().uptimeNanoseconds }
    private static func matches(_ value: String, _ pattern: String) -> Bool {
        value.range(of: "^(?:" + pattern + ")$", options: .regularExpression) != nil
    }
    private static func privateField(_ value: String) -> Bool {
        value.range(of: "password|passwd|secret|token|cookie|authorization|otp", options: [.regularExpression, .caseInsensitive]) != nil
    }
    private static func integer(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(), number.doubleValue.isFinite,
              number.doubleValue.rounded() == number.doubleValue, abs(number.doubleValue) <= 9007199254740991 else { return nil }
        return number.intValue
    }
    private static func boolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }

    public init(directory: URL, applicationID: String, build: String, testBuild: Bool) throws {
        guard testBuild else { throw MinoNetworkError.testBuildRequired }
        guard Self.matches(applicationID, "[A-Za-z0-9_.-]{1,200}"), build.count <= 200 else { throw MinoNetworkError.identityInvalid }
        root = directory; self.applicationID = applicationID; self.build = build
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try Data().write(to: root.appendingPathComponent("events.jsonl"), options: .atomic)
        let previous = root.appendingPathComponent("control.json")
        if let size = try? FileManager.default.attributesOfItem(atPath: previous.path)[.size] as? NSNumber,
           size.intValue <= 65536, let bytes = try? Data(contentsOf: previous),
           let old = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any] {
            ignoredID = old["control_id"] as? String ?? ""; ignoredLease = Self.integer(old["lease_seq"]) ?? -1
        }
        tick()
        let source = DispatchSource.makeTimerSource(queue: DispatchQueue(label: "mino.network.control"))
        source.schedule(deadline: .now(), repeating: .milliseconds(100))
        source.setEventHandler { [weak self] in self?.tick() }
        timer = source; source.resume()
    }
    private func load() throws -> Settings? {
        let file = root.appendingPathComponent("control.json")
        guard FileManager.default.fileExists(atPath: file.path) else { return nil }
        let attributes = try FileManager.default.attributesOfItem(atPath: file.path)
        guard (attributes[.size] as? NSNumber)?.intValue ?? 65537 <= 65536 else { throw MinoNetworkError.controlInvalid }
        let data = try Data(contentsOf: file)
        guard data.count <= 65536, let value = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(value.keys) == Set(["contract", "application_id", "control_id", "session_id", "challenge", "lease_seq", "lease_ms", "conditions", "capture_fields", "disabled"]),
              value["contract"] as? String == "mobile_network_control.v1", value["application_id"] as? String == applicationID,
              let id = value["control_id"] as? String, Self.matches(id, "[A-Za-z0-9_-]{1,100}"),
              let session = value["session_id"] as? String, Self.matches(session, "[A-Za-z0-9_.:-]{1,200}"),
              let challenge = value["challenge"] as? String, Self.matches(challenge, "[a-f0-9]{64}"),
              let lease = Self.integer(value["lease_seq"]), (0...2147483647).contains(lease),
              let ttl = Self.integer(value["lease_ms"]), (1000...10000).contains(ttl),
              let disabled = Self.boolean(value["disabled"]), let conditions = value["conditions"] as? [String: Any],
              Set(conditions.keys) == Set(["offline", "latency_ms", "download_bps", "upload_bps"]),
              let offline = Self.boolean(conditions["offline"]), let latency = Self.integer(conditions["latency_ms"]), (0...30000).contains(latency),
              let download = Self.integer(conditions["download_bps"]), (0...1000000000).contains(download),
              let upload = Self.integer(conditions["upload_bps"]), (0...1000000000).contains(upload),
              let fields = value["capture_fields"] as? [String], fields.count <= 32,
              fields.allSatisfy({ Self.matches($0, "[A-Za-z0-9_.-]{1,256}") && !Self.privateField($0) }) else { throw MinoNetworkError.controlInvalid }
        if id == settings.id && lease == settings.lease || id == ignoredID && lease == ignoredLease { return nil }
        return Settings(id: id, session: session, challenge: challenge, lease: lease,
                        deadline: Self.now() + UInt64(ttl) * 1000000, active: !disabled, offline: offline,
                        latency: latency, download: download, upload: upload, fields: fields)
    }
    private func tick() {
        lock.lock(); defer { lock.unlock() }
        if closed { return }
        do { if let current = try load() { settings = current; error = "" } }
        catch { settings.active = false; self.error = "mino_network_control_invalid" }
        if settings.active && Self.now() > settings.deadline {
            settings.active = false
            emit(settings, ["kind": "lease_expired"])
        }
        writeStatus()
    }
    private func writeStatus() {
        let status: [String: Any] = ["contract": "mobile_network_status.v1", "backend": "urlsession.v1",
            "application_id": applicationID, "build": build, "generation": generation, "control_id": settings.id, "session_id": settings.session,
            "challenge": settings.challenge, "lease_seq": settings.lease, "active": settings.active,
            "conditions": settings.conditions, "error": error, "last_seq": sequence, "scope": "instrumented_urlsession_client"]
        do { try JSONSerialization.data(withJSONObject: status, options: [.sortedKeys]).write(to: root.appendingPathComponent("status.json"), options: .atomic) }
        catch { self.error = "mino_network_status_write_failed" }
    }
    private func emit(_ scope: Settings, _ value: [String: Any]) {
        lock.lock(); defer { lock.unlock() }
        if scope.id.isEmpty { return }
        sequence += 1
        var row = value
        row.merge(["contract": "mobile_network_event.v1", "seq": sequence, "control_id": scope.id,
                   "session_id": scope.session, "challenge": scope.challenge, "application_id": applicationID,
                   "build": build, "generation": generation, "conditions": scope.conditions]) { _, new in new }
        do {
            var raw = try JSONSerialization.data(withJSONObject: row, options: [.sortedKeys]); raw.append(10)
            guard raw.count <= 32768 else { error = "mino_network_event_too_large"; return }
            events.append(raw); eventBytes += raw.count
            while eventBytes > 524288 && !events.isEmpty { eventBytes -= events.removeFirst().count }
            var output = Data(); for item in events { output.append(item) }
            try output.write(to: root.appendingPathComponent("events.jsonl"), options: .atomic)
        } catch { self.error = "mino_network_event_write_failed" }
    }
    private func live(_ scope: Settings) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return settings.active && settings.id == scope.id && Self.now() <= settings.deadline
    }
    private func pause(_ scope: Settings, until: UInt64, cancelled: () -> Bool) throws {
        while live(scope) {
            let now = Self.now()
            if now >= until { return }
            if cancelled() { throw MinoNetworkError.cancelled }
            Thread.sleep(forTimeInterval: min(Double(until - now) / 1000000000, 0.01))
        }
    }

    /// Call before task creation; submit returned request to the app's ORIGINAL URLSession.
    public func begin(_ request: URLRequest) throws -> Request {
        lock.lock(); let scope = settings; lock.unlock()
        let handle = try Request(owner: self, scope: scope, request: request)
        if live(scope) {
            emit(scope, handle.identity.merging(["kind": "request_started"]) { _, new in new })
            if scope.offline {
                handle.complete(error: MinoNetworkError.offline)
                throw MinoNetworkError.offline
            }
            try pause(scope, until: handle.started + UInt64(scope.latency) * 1000000, cancelled: { handle.cancelled })
        }
        return handle
    }

    public final class Request: @unchecked Sendable {
        private let owner: MinoNetwork
        fileprivate let scope: Settings
        fileprivate let started = MinoNetwork.now()
        fileprivate let identity: [String: Any]
        public private(set) var request: URLRequest
        private let lock = NSRecursiveLock()
        private var hasHeaders = false, ended = false
        private var status = 0, bytes = 0, uploadBytes = 0
        private var captured = Data(), digest = SHA256()
        private var downloadStarted: UInt64 = 0
        private var isCancelled = false
        public var cancelled: Bool {
            lock.lock(); defer { lock.unlock() }
            return isCancelled
        }
        private var uploadData: Data?
        private var originalStream: InputStream?

        fileprivate init(owner: MinoNetwork, scope: Settings, request: URLRequest) throws {
            guard let url = request.url, let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
                  let host = components.host, host.count <= 253, components.percentEncodedPath.count <= 2048,
                  ["http", "https"].contains(components.scheme ?? ""),
                  ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"].contains(request.httpMethod ?? "GET") else { throw MinoNetworkError.identityInvalid }
            self.owner = owner; self.scope = scope; self.request = request
            identity = ["request_id": UUID().uuidString, "method": request.httpMethod ?? "GET",
                        "path": components.percentEncodedPath.isEmpty ? "/" : components.percentEncodedPath, "host": host]
            uploadData = request.httpBody; originalStream = request.httpBodyStream
            if owner.live(scope), scope.upload > 0, uploadData != nil || originalStream != nil {
                self.request.httpBody = nil
                self.request.httpBodyStream = makeBodyStream()
                if let data = uploadData { self.request.setValue(String(data.count), forHTTPHeaderField: "Content-Length") }
            }
        }
        /// Only data-backed bodies can be replayed. Never replay a caller-owned one-shot stream.
        public func newBodyStream() -> InputStream? {
            lock.lock(); defer { lock.unlock() }
            if uploadData == nil { return nil }
            return makeBodyStream()
        }
        private func makeBodyStream() -> InputStream? {
            guard let stream = uploadData.map({ InputStream(data: $0) }) ?? originalStream else { return nil }
            return PacedInputStream(source: stream, request: self, rate: scope.upload)
        }
        fileprivate func uploaded(_ count: Int, start: UInt64, total: Int, rate: Int) throws {
            lock.lock(); uploadBytes += count; lock.unlock()
            if rate > 0 { try owner.pause(scope, until: start + UInt64(Double(total) / Double(rate) * 1000000000), cancelled: { self.cancelled }) }
        }
        /// Call before forwarding didReceive response to the original app logic.
        public func headers(_ response: HTTPURLResponse) {
            lock.lock(); defer { lock.unlock() }
            if ended { return }
            hasHeaders = true; status = response.statusCode; downloadStarted = MinoNetwork.now()
            owner.emit(scope, evidence(kind: "response_headers"))
        }
        /// Call before forwarding each chunk. Bounded buffering and monotonic pacing backpressure the delegate queue.
        public func receive(_ data: Data) throws {
            lock.lock(); defer { lock.unlock() }
            guard !ended && hasHeaders else { throw MinoNetworkError.identityInvalid }
            digest.update(data: data); bytes += data.count
            if captured.count < MinoNetwork.bodyLimit { captured.append(data.prefix(MinoNetwork.bodyLimit - captured.count)) }
            if scope.download > 0 {
                try owner.pause(scope, until: downloadStarted + UInt64(Double(bytes) / Double(scope.download) * 1000000000), cancelled: { self.cancelled })
            }
        }
        public func cancel() { lock.lock(); isCancelled = true; lock.unlock() }
        private func evidence(kind: String) -> [String: Any] {
            identity.merging(["kind": kind, "status": status, "elapsed_ms": Int((MinoNetwork.now() - started) / 1000000),
                "download_bytes": bytes, "upload_bytes": uploadBytes, "control_active_at_end": owner.live(scope)]) { _, new in new }
        }
        private func field(_ json: Any, path: String) -> Any? {
            var value: Any? = json
            for key in path.split(separator: ".").map(String.init) {
                if let dictionary = value as? [String: Any] { value = dictionary[key] }
                else if let array = value as? [Any], let index = Int(key), index >= 0, index < array.count { value = array[index] }
                else { return nil }
            }
            return value
        }
        private func safe(_ value: Any, depth: Int = 0) -> Bool {
            if depth > 6 { return false }
            if let dictionary = value as? [String: Any] {
                return dictionary.count <= 50 && dictionary.allSatisfy { !MinoNetwork.privateField($0.key) && safe($0.value, depth: depth + 1) }
            }
            if let array = value as? [Any] { return array.count <= 50 && array.allSatisfy { safe($0, depth: depth + 1) } }
            if let text = value as? String { return text.count <= 2048 }
            return value is NSNumber || value is NSNull
        }
        /// Call exactly once from didCompleteWithError, including cancellation; no request is replayed by this SDK.
        public func complete(error: Error?) {
            lock.lock(); defer { lock.unlock() }
            if ended { return }; ended = true
            var row = evidence(kind: error == nil ? "response_end" : "response_error")
            if let error = error {
                let native = error as NSError
                let code = error as? MinoNetworkError
                row["error_code"] = code == .offline ? "offline" : cancelled || code == .cancelled || native.code == NSURLErrorCancelled ? "cancelled" : "io_error"
                if !hasHeaders { row["status"] = 0 }
            } else {
                let available = hasHeaders && bytes <= MinoNetwork.bodyLimit
                var body: [String: Any] = ["available": available, "truncated": !available, "size_bytes": bytes,
                    "sha256": digest.finalize().map({ String(format: "%02x", $0) }).joined(), "format": "unknown", "fields": [String: Any]()]
                if available {
                    if let json = try? JSONSerialization.jsonObject(with: captured, options: [.fragmentsAllowed]) {
                        body["format"] = "json"
                        var fields: [String: Any] = [:]
                        for path in scope.fields {
                            let value = field(json, path: path)
                            var observed: [String: Any] = ["found": value != nil, "available": value.map({ safe($0) }) ?? true]
                            if observed["available"] as? Bool == true { observed["value"] = value ?? NSNull() }
                            fields[path] = observed
                        }
                        body["fields"] = fields
                    } else { body["format"] = "non_json" }
                }
                row["body"] = body
            }
            owner.emit(scope, row)
        }
    }
    private final class PacedInputStream: InputStream, StreamDelegate, @unchecked Sendable {
        private let source: InputStream
        private let request: Request
        private let rate: Int
        private var started: UInt64 = 0, bytes = 0
        private var failure: Error?
        private weak var receiver: StreamDelegate?
        init(source: InputStream, request: Request, rate: Int) {
            self.source = source; self.request = request; self.rate = rate
            super.init(data: Data()); source.delegate = self
        }
        override var delegate: StreamDelegate? { get { receiver } set { receiver = newValue } }
        override func open() { started = MinoNetwork.now(); source.open() }
        override func close() { source.close() }
        override var hasBytesAvailable: Bool { source.hasBytesAvailable }
        override var streamStatus: Stream.Status { failure == nil ? source.streamStatus : .error }
        override var streamError: Error? { failure ?? source.streamError }
        override func getBuffer(_ buffer: UnsafeMutablePointer<UnsafeMutablePointer<UInt8>?>, length: UnsafeMutablePointer<Int>) -> Bool { false }
        override func read(_ buffer: UnsafeMutablePointer<UInt8>, maxLength len: Int) -> Int {
            if request.cancelled { failure = MinoNetworkError.cancelled; return -1 }
            let count = source.read(buffer, maxLength: min(len, 8192))
            if count > 0 {
                bytes += count
                do { try request.uploaded(count, start: started, total: bytes, rate: rate) }
                catch { failure = error; return -1 }
            }
            return count
        }
        override func schedule(in aRunLoop: RunLoop, forMode mode: RunLoop.Mode) { source.schedule(in: aRunLoop, forMode: mode) }
        override func remove(from aRunLoop: RunLoop, forMode mode: RunLoop.Mode) { source.remove(from: aRunLoop, forMode: mode) }
        func stream(_ aStream: Stream, handle eventCode: Stream.Event) { receiver?.stream?(self, handle: eventCode) }
    }
    public func close() {
        lock.lock(); defer { lock.unlock() }
        settings.active = false; closed = true; timer?.cancel(); timer = nil; writeStatus()
    }
    deinit { close() }
}
