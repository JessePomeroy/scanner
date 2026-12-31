import Foundation

enum ReconstructionMaskProfile: String, Equatable, Sendable {
    case sceneGeometry = "scene_geometry"
    case objectForeground = "object_foreground"

    var title: String {
        switch self {
        case .sceneGeometry: return "Scene"
        case .objectForeground: return "Object Foreground"
        }
    }
}

/// How the workstation should process an uploaded scan.
enum ScanUploadFlow: Equatable, Sendable {
    /// The workstation pauses for one box around the object, then builds the model.
    case objectBox
    /// The earlier flow with mask and 3D-region review steps.
    case review(ReconstructionMaskProfile)

    var queryItems: [URLQueryItem] {
        switch self {
        case .objectBox:
            return [
                URLQueryItem(name: "run_reconstruction", value: "true"),
                URLQueryItem(name: "object_preset", value: "preview"),
            ]
        case .review(let maskProfile):
            return [
                URLQueryItem(name: "run_reconstruction", value: "true"),
                URLQueryItem(name: "run_dense", value: "true"),
                URLQueryItem(name: "run_openmvs", value: "true"),
                URLQueryItem(name: "scope_mode", value: "auto_roi"),
                URLQueryItem(name: "mask_profile", value: maskProfile.rawValue),
                URLQueryItem(name: "review_scope", value: "true"),
            ]
        }
    }
}

protocol ScanUploading {
    func uploadScan(
        archiveURL: URL,
        baseURL: URL,
        flow: ScanUploadFlow
    ) async throws -> ReconstructionJob
}

extension ScanUploading {
    func uploadScan(
        archiveURL: URL,
        baseURL: URL,
        maskProfile: ReconstructionMaskProfile
    ) async throws -> ReconstructionJob {
        try await uploadScan(
            archiveURL: archiveURL,
            baseURL: baseURL,
            flow: .review(maskProfile)
        )
    }

    func uploadScan(archiveURL: URL, baseURL: URL) async throws -> ReconstructionJob {
        try await uploadScan(
            archiveURL: archiveURL,
            baseURL: baseURL,
            flow: .review(.sceneGeometry)
        )
    }
}

protocol ScanUploadTransport {
    func upload(for request: URLRequest, fromFile bodyURL: URL) async throws -> (Data, URLResponse)
    /// Without a body for a plain GET, which cannot have one.
    func send(_ request: URLRequest, body: Data?) async throws -> (Data, URLResponse)
}

enum ScanUploadClientError: LocalizedError, Equatable {
    case archiveNotFound
    case archiveMustBeZip
    case archiveIsSymbolicLink
    case multipartBodyCreationFailed
    case invalidResponse
    case httpStatus(Int)
    case invalidPayload

    var errorDescription: String? {
        switch self {
        case .archiveNotFound:
            return "The exported scan ZIP could not be found."
        case .archiveMustBeZip:
            return "Only exported ZIP scan packages can be uploaded."
        case .archiveIsSymbolicLink:
            return "The scan ZIP must be stored directly in the app's gallery."
        case .multipartBodyCreationFailed:
            return "The scan ZIP could not be prepared for upload."
        case .invalidResponse:
            return "The backend returned an invalid upload response."
        case .httpStatus(let status):
            return "The backend returned HTTP status \(status) during upload."
        case .invalidPayload:
            return "The uploaded job response could not be decoded."
        }
    }
}

struct URLSessionScanUploadTransport: ScanUploadTransport {
    /// The shared session keeps every part it has sent in memory. One without a cache does not.
    private static let session: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        return URLSession(configuration: configuration)
    }()

    func upload(for request: URLRequest, fromFile bodyURL: URL) async throws -> (Data, URLResponse) {
        try await Self.session.upload(for: request, fromFile: bodyURL)
    }

    func send(_ request: URLRequest, body: Data?) async throws -> (Data, URLResponse) {
        guard let body else { return try await Self.session.data(for: request) }
        return try await Self.session.upload(for: request, from: body)
    }
}

private enum ScanUploadHousekeeping {
    private static let removeAbandonedBodiesOnce: Void = {
        let fileManager = FileManager.default
        let candidates = try? fileManager.contentsOfDirectory(
            at: fileManager.temporaryDirectory,
            includingPropertiesForKeys: [.isRegularFileKey, .isSymbolicLinkKey]
        )
        for candidate in candidates ?? []
        where candidate.lastPathComponent.hasPrefix("scanner-upload-")
            && candidate.pathExtension == "multipart" {
            guard let values = try? candidate.resourceValues(
                forKeys: [.isRegularFileKey, .isSymbolicLinkKey]
            ), values.isRegularFile == true || values.isSymbolicLink == true else {
                continue
            }
            try? fileManager.removeItem(at: candidate)
        }
    }()

    static func removeAbandonedBodies() {
        _ = removeAbandonedBodiesOnce
    }
}

struct HTTPScanUploadClient: ScanUploading {
    private let transport: ScanUploadTransport
    private let retryDelay: @Sendable (Int) async throws -> Void

    init(
        transport: ScanUploadTransport = URLSessionScanUploadTransport(),
        retryDelay: @escaping @Sendable (Int) async throws -> Void = { failures in
            try await Task.sleep(for: .seconds(min(1 << min(failures, 4), 10)))
        }
    ) {
        ScanUploadHousekeeping.removeAbandonedBodies()
        self.transport = transport
        self.retryDelay = retryDelay
    }

    func uploadScan(
        archiveURL: URL,
        baseURL: URL,
        flow: ScanUploadFlow
    ) async throws -> ReconstructionJob {
        try Self.validateArchive(archiveURL)
        let scansEndpoint = try ReconstructionBackendEndpoint.scansURL(baseURL: baseURL)
        guard var endpointComponents = URLComponents(
            url: scansEndpoint,
            resolvingAgainstBaseURL: false
        ) else {
            throw ReconstructionJobClientError.invalidBaseURL
        }
        endpointComponents.queryItems = flow.queryItems
        guard let endpoint = endpointComponents.url else {
            throw ReconstructionJobClientError.invalidBaseURL
        }

        if let job = try await ResumableScanUpload(
            archiveURL: archiveURL,
            uploadsURL: ReconstructionBackendEndpoint.uploadsURL(baseURL: baseURL),
            scansURL: scansEndpoint,
            options: endpointComponents.queryItems ?? [],
            transport: transport,
            retryDelay: retryDelay
        ).run() {
            return job
        }
        // Every backend takes the whole ZIP in one request.
        let boundary = "ScannerBoundary-\(UUID().uuidString)"

        let multipart: MultipartFormUpload
        do {
            try Task.checkCancellation()
            let buildTask = Task.detached(priority: .userInitiated) {
                try MultipartFormUpload.create(
                    archiveURL: archiveURL,
                    boundary: boundary
                )
            }
            let builtMultipart = try await withTaskCancellationHandler {
                try await buildTask.value
            } onCancel: {
                buildTask.cancel()
            }
            if Task.isCancelled {
                try? FileManager.default.removeItem(at: builtMultipart.bodyURL)
                throw CancellationError()
            }
            multipart = builtMultipart
        } catch is CancellationError {
            throw CancellationError()
        } catch let error as ScanUploadClientError {
            throw error
        } catch {
            throw ScanUploadClientError.multipartBodyCreationFailed
        }
        defer {
            try? FileManager.default.removeItem(at: multipart.bodyURL)
        }

        var request = URLRequest(url: endpoint)
        request.httpMethod = "POST"
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = 10 * 60
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue(
            "multipart/form-data; boundary=\(boundary)",
            forHTTPHeaderField: "Content-Type"
        )
        request.setValue(String(multipart.byteCount), forHTTPHeaderField: "Content-Length")

        let (data, response) = try await transport.upload(for: request, fromFile: multipart.bodyURL)
        guard let response = response as? HTTPURLResponse else {
            throw ScanUploadClientError.invalidResponse
        }
        guard (200...299).contains(response.statusCode) else {
            throw ScanUploadClientError.httpStatus(response.statusCode)
        }

        do {
            return try JSONDecoder().decode(ReconstructionJob.self, from: data)
        } catch {
            throw ScanUploadClientError.invalidPayload
        }
    }

    private static func validateArchive(_ archiveURL: URL) throws {
        guard archiveURL.isFileURL,
              archiveURL.pathExtension.lowercased() == "zip" else {
            throw ScanUploadClientError.archiveMustBeZip
        }

        let values: URLResourceValues
        do {
            values = try archiveURL.resourceValues(
                forKeys: [.isRegularFileKey, .isSymbolicLinkKey]
            )
        } catch {
            throw ScanUploadClientError.archiveNotFound
        }
        guard values.isSymbolicLink != true else {
            throw ScanUploadClientError.archiveIsSymbolicLink
        }
        guard values.isRegularFile == true else {
            throw ScanUploadClientError.archiveNotFound
        }
    }
}

/// Sends the scan ZIP in parts. After a lost connection it goes on from the last byte
/// the computer stored, so locking the phone or leaving Wi-Fi does not start it over.
///
/// If the computer answers in a way the app cannot use, the ZIP goes in one request instead,
/// but only once it is certain that the parts have not become a scan.
private struct ResumableScanUpload {
    let archiveURL: URL
    let uploadsURL: URL
    let scansURL: URL
    let options: [URLQueryItem]
    let transport: ScanUploadTransport
    let retryDelay: @Sendable (Int) async throws -> Void

    private static let partSize = 8 * 1024 * 1024
    /// About five minutes without one more byte stored. Time asleep does not count.
    private static let maximumLostConnections = 30
    /// A computer that is in reach and still takes nothing this often will not take the rest.
    private static let maximumRefusals = 8
    private static let maximumReopenings = 3

    private struct Opened: Decodable {
        let id: String

        enum CodingKeys: String, CodingKey {
            case id = "upload_id"
        }
    }

    private struct Stored: Decodable {
        let offset: UInt64
    }

    /// Returns nil when the ZIP has to be sent in one request.
    func run() async throws -> ReconstructionJob? {
        let archive: FileHandle
        let size: UInt64
        do {
            archive = try FileHandle(forReadingFrom: archiveURL)
            size = try archive.seekToEnd()
        } catch {
            throw ScanUploadClientError.archiveNotFound
        }
        defer { try? archive.close() }

        // Without an open upload, an unreachable or full backend is reported at once.
        guard var uploadID = try await open(size: size) else { return nil }
        var offset: UInt64 = 0
        var furthest: UInt64 = 0
        var needsOffset = false
        var isGone = false
        var mayBeScan = false
        var lostConnections = 0
        var refusals = 0
        var reopenings = 0

        func advance(to stored: UInt64) {
            offset = stored
            guard stored > furthest else { return }
            furthest = stored
            lostConnections = 0
            refusals = 0
        }

        while true {
            do {
                if isGone {
                    guard reopenings < Self.maximumReopenings,
                          let reopened = try await open(size: size) else { return nil }
                    reopenings += 1
                    uploadID = reopened
                    (offset, furthest) = (0, 0)
                    (isGone, needsOffset) = (false, false)
                }
                if needsOffset {
                    let stored = try await storedOffset(of: uploadID, size: size)
                    needsOffset = false
                    refusals += 1
                    advance(to: stored)
                }
                while offset < size {
                    advance(to: try await send(partOf: archive, from: offset, to: uploadID))
                }
                mayBeScan = true
                return try await request("POST", uploadsURL, "\(uploadID)/finish", timeout: 120)
            } catch {
                if Task.isCancelled {
                    await discard(uploadID)
                    throw CancellationError()
                }
                let reaction = Self.reaction(to: error)
                switch reaction {
                case .report:
                    throw error
                case .goOn:
                    guard lostConnections < Self.maximumLostConnections else { throw error }
                    lostConnections += 1
                    // A finish whose answer was lost is only repeated: the scan may exist by now.
                    if offset < size { needsOffset = true }
                case .askForOffset:
                    isGone = needsOffset && error as? ScanUploadClientError == .httpStatus(404)
                    refusals += 1
                    needsOffset = true
                case .useOneRequest:
                    break
                }

                let givesUp = reaction == .useOneRequest || refusals > Self.maximumRefusals
                if givesUp || isGone {
                    if mayBeScan {
                        if let job = try await scan(from: uploadID, or: error) { return job }
                        mayBeScan = false
                    } else if givesUp {
                        await discard(uploadID)
                    }
                    if givesUp { return nil }
                }

                do {
                    try await retryDelay(max(lostConnections, refusals) - 1)
                } catch {
                    await discard(uploadID)
                    throw CancellationError()
                }
            }
        }
    }

    /// Returns nil when the backend has no resumable uploads, or none the app can use.
    private func open(size: UInt64) async throws -> String? {
        do {
            let opened: Opened = try await request(
                "POST",
                uploadsURL,
                nil,
                query: [URLQueryItem(name: "size", value: String(size))] + options
            )
            return opened.id
        } catch {
            switch Self.reaction(to: error) {
            case .goOn, .report: throw error
            case .askForOffset, .useOneRequest: return nil
            }
        }
    }

    private func storedOffset(of uploadID: String, size: UInt64) async throws -> UInt64 {
        let stored: Stored = try await request("POST", uploadsURL, "\(uploadID)/resume")
        guard stored.offset <= size else { throw ScanUploadClientError.invalidPayload }
        return stored.offset
    }

    private func send(
        partOf archive: FileHandle,
        from offset: UInt64,
        to uploadID: String
    ) async throws -> UInt64 {
        let part = try autoreleasepool {
            try archive.seek(toOffset: offset)
            return try archive.read(upToCount: Self.partSize) ?? Data()
        }
        guard !part.isEmpty else { throw ScanUploadClientError.archiveNotFound }
        let stored: Stored = try await request(
            "PATCH",
            uploadsURL,
            uploadID,
            query: [URLQueryItem(name: "offset", value: String(offset))],
            body: part
        )
        guard (offset...offset + UInt64(part.count)).contains(stored.offset) else {
            throw ScanUploadClientError.invalidPayload
        }
        // The computer stops waiting for a phone that fell asleep and keeps what it has.
        guard stored.offset > offset else { throw URLError(.networkConnectionLost) }
        return stored.offset
    }

    /// The scan this upload became, or nil once it is certain that there is none.
    /// Otherwise throws `reason`: an error message is better than the same scan twice.
    private func scan(from uploadID: String, or reason: Error) async throws -> ReconstructionJob? {
        var lostConnections = 0
        while true {
            do {
                // The computer refuses to delete an upload that has become a scan, and a
                // deleted one can no longer become one.
                var isDeleted = false
                do {
                    let answer: [String: String] = try await request("DELETE", uploadsURL, uploadID)
                    isDeleted = answer["deleted"] == uploadID
                } catch ScanUploadClientError.httpStatus(404) {
                    isDeleted = true
                } catch where Self.reaction(to: error) != .goOn {
                    // The scan itself may still answer.
                }
                do {
                    return try await request("GET", scansURL, uploadID, body: nil)
                } catch ScanUploadClientError.httpStatus(404) where isDeleted {
                    return nil
                }
            } catch {
                if Task.isCancelled { throw CancellationError() }
                guard Self.reaction(to: error) == .goOn,
                      lostConnections < Self.maximumLostConnections else { throw reason }
                try await retryDelay(lostConnections)
                lostConnections += 1
            }
        }
    }

    private func request<Answer: Decodable>(
        _ method: String,
        _ baseURL: URL,
        _ path: String?,
        query: [URLQueryItem] = [],
        body: Data? = Data(),
        timeout: TimeInterval = 60
    ) async throws -> Answer {
        let url = path.map { baseURL.appendingPathComponent($0, isDirectory: false) } ?? baseURL
        var request = URLRequest(url: query.isEmpty ? url : url.appending(queryItems: query))
        request.httpMethod = method
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = timeout
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if body != nil {
            request.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type")
        }

        let (data, response) = try await transport.send(request, body: body)
        guard let response = response as? HTTPURLResponse else {
            throw ScanUploadClientError.invalidResponse
        }
        guard (200...299).contains(response.statusCode) else {
            throw ScanUploadClientError.httpStatus(response.statusCode)
        }
        do {
            return try JSONDecoder().decode(Answer.self, from: data)
        } catch {
            throw ScanUploadClientError.invalidPayload
        }
    }

    /// Frees the computer's disk at once; without this it does so itself after a day.
    private func discard(_ uploadID: String) async {
        await Task {
            let _: [String: String]? = try? await request("DELETE", uploadsURL, uploadID, timeout: 5)
        }.value
    }

    private enum Reaction {
        case goOn
        case askForOffset
        case useOneRequest
        case report
    }

    private static func reaction(to error: Error) -> Reaction {
        switch error {
        case URLError.badServerResponse, URLError.cannotParseResponse:
            return .useOneRequest
        case is URLError, ScanUploadClientError.httpStatus(502),
             ScanUploadClientError.httpStatus(503), ScanUploadClientError.httpStatus(504):
            return .goOn
        case ScanUploadClientError.httpStatus(404), ScanUploadClientError.httpStatus(409):
            return .askForOffset
        case ScanUploadClientError.httpStatus(507):
            return .report
        case ScanUploadClientError.httpStatus, ScanUploadClientError.invalidPayload,
             ScanUploadClientError.invalidResponse:
            return .useOneRequest
        default:
            return .report
        }
    }
}

struct InMemoryScanUploadClient: ScanUploading {
    let handler: (URL, URL) async throws -> ReconstructionJob

    func uploadScan(
        archiveURL: URL,
        baseURL: URL,
        flow: ScanUploadFlow
    ) async throws -> ReconstructionJob {
        try await handler(archiveURL, baseURL)
    }
}

private struct MultipartFormUpload: Sendable {
    let bodyURL: URL
    let byteCount: Int64

    static func create(archiveURL: URL, boundary: String) throws -> MultipartFormUpload {
        let fileManager = FileManager.default
        let bodyURL = fileManager.temporaryDirectory
            .appendingPathComponent("scanner-upload-\(UUID().uuidString).multipart")
        guard fileManager.createFile(atPath: bodyURL.path, contents: nil) else {
            throw ScanUploadClientError.multipartBodyCreationFailed
        }

        do {
            try Task.checkCancellation()
            let output = try FileHandle(forWritingTo: bodyURL)
            defer {
                try? output.close()
            }
            let input = try FileHandle(forReadingFrom: archiveURL)
            defer {
                try? input.close()
            }

            let filename = sanitizedFilename(archiveURL.lastPathComponent)
            let header = "--\(boundary)\r\n"
                + "Content-Disposition: form-data; name=\"file\"; filename=\"\(filename)\"\r\n"
                + "Content-Type: application/zip\r\n"
                + "\r\n"
            try output.write(contentsOf: Data(header.utf8))

            while let chunk = try input.read(upToCount: 1024 * 1024), !chunk.isEmpty {
                try Task.checkCancellation()
                try output.write(contentsOf: chunk)
            }

            let footer = "\r\n--\(boundary)--\r\n"
            try output.write(contentsOf: Data(footer.utf8))
            try output.synchronize()
            let byteCount = try output.offset()
            return MultipartFormUpload(bodyURL: bodyURL, byteCount: Int64(byteCount))
        } catch is CancellationError {
            try? fileManager.removeItem(at: bodyURL)
            throw CancellationError()
        } catch {
            try? fileManager.removeItem(at: bodyURL)
            if let error = error as? ScanUploadClientError {
                throw error
            }
            throw ScanUploadClientError.multipartBodyCreationFailed
        }
    }

    private static func sanitizedFilename(_ filename: String) -> String {
        let invalid = CharacterSet(charactersIn: "\\\"\r\n")
        let parts = filename.components(separatedBy: invalid)
        let sanitized = parts.joined(separator: "_")
        return sanitized.isEmpty ? "scan.zip" : sanitized
    }
}
