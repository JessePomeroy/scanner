import Foundation

struct StubScanUploadTransport: ScanUploadTransport {
    let handler: (URLRequest, URL) async throws -> (Data, URLResponse)

    func upload(for request: URLRequest, fromFile bodyURL: URL) async throws -> (Data, URLResponse) {
        try await handler(request, bodyURL)
    }

    /// A backend from before resumable uploads.
    func send(_ request: URLRequest, body: Data?) async throws -> (Data, URLResponse) {
        try answer(404, to: request)
    }
}

func answer(_ status: Int, _ body: Any? = nil, to request: URLRequest) throws -> (Data, URLResponse) {
    (
        try body.map { try JSONSerialization.data(withJSONObject: $0) } ?? Data(),
        HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!
    )
}

/// Stands in for the backend's uploads and for the network in front of them.
actor FakeComputer: ScanUploadTransport {
    enum Trouble {
        case fine
        case dropAfter(Int)
        case loseAnswer
        case offline
        case refuse(Int)
        /// Does what was asked, but answers this instead.
        case answer(Int, String)
        case answerOffset(Int)
        case forgetUpload
        case hang
    }

    private var troubles: [String: [Trouble]]
    private var uploads: [String: (size: Int, bytes: Data)] = [:]
    /// The scans made from parts.
    private(set) var scans: [String: Data] = [:]
    /// The scans sent in one request.
    private(set) var wholeScans: [(request: URLRequest, body: Data)] = []
    private(set) var log: [String] = []
    private(set) var receivedBytes = 0
    private(set) var options: [String: String] = [:]

    /// `troubles` are met in order by the requests of each kind:
    /// open, part, resume, finish, delete, ask, whole.
    init(_ troubles: [String: [Trouble]] = [:]) {
        self.troubles = troubles
    }

    var openUploadCount: Int { uploads.count }

    private func nextTrouble(_ kind: String) -> Trouble? {
        log.append(kind)
        return troubles[kind]?.isEmpty == false ? troubles[kind]!.removeFirst() : nil
    }

    func upload(for request: URLRequest, fromFile bodyURL: URL) async throws -> (Data, URLResponse) {
        switch nextTrouble("whole") {
        case .refuse(let code): return try answer(code, to: request)
        case .offline: throw URLError(.notConnectedToInternet)
        default: break
        }
        wholeScans.append((request, try Data(contentsOf: bodyURL)))
        return try answer(200, ["scan_id": "whole", "status": "processing", "stage": "queued"], to: request)
    }

    func send(_ request: URLRequest, body: Data?) async throws -> (Data, URLResponse) {
        let url = request.url!
        let query = Dictionary(uniqueKeysWithValues: (
            URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
        ).map { ($0.name, $0.value ?? "") })
        let last = url.lastPathComponent
        let kind: String
        let id: String
        switch (request.httpMethod, last) {
        case ("PATCH", _): (kind, id) = ("part", last)
        case ("DELETE", _): (kind, id) = ("delete", last)
        case ("GET", _):
            (kind, id) = ("ask", last)
            guard body == nil, url.path == "/api/scans/\(last)" else {
                throw ScanUploadVerificationError.assertionFailed("Unexpected question \(url)")
            }
        case (_, "resume"), (_, "finish"): (kind, id) = (last, url.deletingLastPathComponent().lastPathComponent)
        default: (kind, id) = ("open", "")
        }

        var body = body ?? Data()
        var losesAnswer = false
        var replacement: (Int, String)?
        switch nextTrouble(kind) {
        case .dropAfter(let count): (body, losesAnswer) = (body.prefix(count), true)
        case .loseAnswer: losesAnswer = true
        case .offline: throw URLError(.notConnectedToInternet)
        case .refuse(let code): return try answer(code, to: request)
        case .answer(let code, let text): replacement = (code, text)
        case .answerOffset(let offset): return try answer(200, ["offset": offset], to: request)
        case .forgetUpload: uploads[id] = nil
        case .hang: try await Task.sleep(for: .seconds(60))
        case .fine, nil: break
        }

        var status: Int
        var reply: Any?
        switch kind {
        case "open":
            let new = UUID().uuidString.lowercased()
            uploads[new] = (Int(query["size"]!)!, Data())
            options = query.filter { $0.key != "size" }
            status = 200
            reply = ["upload_id": new, "offset": 0] as [String: Any]
        case "part":
            if let upload = uploads[id], upload.bytes.count == Int(query["offset"]!) {
                receivedBytes += body.count
                uploads[id]!.bytes += body
                status = 200
                reply = ["offset": uploads[id]!.bytes.count]
            } else {
                status = uploads[id] == nil ? 404 : 409
            }
        case "resume":
            status = uploads[id] == nil ? 404 : 200
            reply = uploads[id].map { ["offset": $0.bytes.count] }
        case "finish":
            if let upload = uploads[id], upload.bytes.count == upload.size {
                scans[id] = upload.bytes
                uploads[id] = nil
            }
            status = scans[id] != nil ? 200 : uploads[id] == nil ? 404 : 409
            reply = scans[id] == nil ? nil : ["scan_id": id, "status": "processing", "stage": "queued"]
        case "ask":
            status = scans[id] != nil ? 200 : 404
            reply = scans[id] == nil ? nil : ["scan_id": id, "status": "processing", "stage": "queued"]
        default:
            status = scans[id] != nil ? 409 : uploads.removeValue(forKey: id) == nil ? 404 : 200
            reply = status == 200 ? ["deleted": id] : nil
        }
        if losesAnswer { throw URLError(.networkConnectionLost) }
        if let (code, text) = replacement {
            return (Data(text.utf8), try answer(code, to: request).1)
        }
        return try answer(status, reply, to: request)
    }
}

actor DelayCounter {
    private(set) var count = 0
    func add() { count += 1 }
}

actor Gate {
    private var isOpen = false
    func open() { isOpen = true }
    func wait() async {
        while !isOpen { try? await Task.sleep(for: .milliseconds(1)) }
    }
}

actor UploadBodyCapture {
    private(set) var bodyURL: URL?

    func record(_ url: URL) {
        bodyURL = url
    }
}

enum ScanUploadVerificationError: Error {
    case assertionFailed(String)
}

@main
struct VerifyScanUploadClient {
    @MainActor
    static func main() async throws {
        let archiveURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("scanner-upload-verifier-\(UUID().uuidString).zip")
        let archiveBytes = Data("zip-verifier-payload".utf8)
        try archiveBytes.write(to: archiveURL, options: .atomic)
        defer {
            try? FileManager.default.removeItem(at: archiveURL)
        }

        let capture = UploadBodyCapture()
        let successPayload = Self.jobPayload(
            scanID: "uploaded-job",
            status: "validated",
            message: "Scan package validated. Reconstruction was not requested."
        )
        let successTransport = StubScanUploadTransport { request, bodyURL in
            await capture.record(bodyURL)
            try require(request.httpMethod == "POST", "Expected POST upload")
            try require(request.url?.path == "/api/scans", "Expected nested scans endpoint")
            guard let requestURL = request.url else {
                throw ScanUploadVerificationError.assertionFailed("Expected upload URL")
            }
            let queryItems = URLComponents(
                url: requestURL,
                resolvingAgainstBaseURL: false
            )?.queryItems ?? []
            let query = Dictionary(uniqueKeysWithValues: queryItems.compactMap { item in
                item.value.map { (item.name, $0) }
            })
            try require(query["run_reconstruction"] == "true", "Expected reconstruction request")
            try require(query["run_dense"] == "true", "Expected dense reconstruction request")
            try require(query["run_openmvs"] == "true", "Expected OpenMVS request")
            try require(query["scope_mode"] == "auto_roi", "Expected automatic ROI scope request")
            try require(
                query["mask_profile"] == "scene_geometry",
                "Expected full-image scene alignment mask profile"
            )
            try require(query["review_scope"] == "true", "Expected sparse scope-review pause")

            let body = try Data(contentsOf: bodyURL)
            let contentType = request.value(forHTTPHeaderField: "Content-Type") ?? ""
            guard let boundary = contentType.components(separatedBy: "boundary=").last,
                  contentType.hasPrefix("multipart/form-data;") else {
                throw ScanUploadVerificationError.assertionFailed("Missing multipart boundary")
            }
            try require(
                request.value(forHTTPHeaderField: "Content-Length") == String(body.count),
                "Expected exact multipart content length"
            )
            try require(
                body.range(of: Data("name=\"file\"".utf8)) != nil,
                "Expected file form field"
            )
            try require(
                body.range(of: Data("filename=\"\(archiveURL.lastPathComponent)\"".utf8)) != nil,
                "Expected sanitized archive filename"
            )
            try require(
                body.range(of: archiveBytes) != nil,
                "Expected archive bytes in multipart body"
            )
            try require(
                body.suffix(Data("\r\n--\(boundary)--\r\n".utf8).count)
                    == Data("\r\n--\(boundary)--\r\n".utf8),
                "Expected closing multipart boundary"
            )

            let response = HTTPURLResponse(
                url: request.url!,
                statusCode: 200,
                httpVersion: nil,
                headerFields: ["Content-Type": "application/json"]
            )!
            return (successPayload, response)
        }
        let abandonedBodyURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("scanner-upload-\(UUID().uuidString).multipart")
        try Data("abandoned-body".utf8).write(to: abandonedBodyURL)
        let client = HTTPScanUploadClient(transport: successTransport)
        try require(
            !FileManager.default.fileExists(atPath: abandonedBodyURL.path),
            "Expected abandoned multipart cleanup when the first client starts"
        )
        let job = try await client.uploadScan(
            archiveURL: archiveURL,
            baseURL: URL(string: "http://127.0.0.1:8000/api")!
        )
        try require(job.scanID == "uploaded-job", "Expected decoded uploaded job")
        if let bodyURL = await capture.bodyURL {
            try require(
                !FileManager.default.fileExists(atPath: bodyURL.path),
                "Expected multipart body cleanup after success"
            )
        } else {
            throw ScanUploadVerificationError.assertionFailed("Expected captured multipart body")
        }

        let objectProfileTransport = StubScanUploadTransport { request, _ in
            let queryItems = URLComponents(
                url: request.url!,
                resolvingAgainstBaseURL: false
            )?.queryItems ?? []
            let profile = queryItems.first(where: { $0.name == "mask_profile" })?.value
            try require(
                profile == "object_foreground",
                "Expected object scans to request foreground-only alignment"
            )
            return (
                successPayload,
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )!
            )
        }
        _ = try await HTTPScanUploadClient(transport: objectProfileTransport).uploadScan(
            archiveURL: archiveURL,
            baseURL: URL(string: "http://127.0.0.1:8000/api")!,
            maskProfile: .objectForeground
        )

        let objectBoxTransport = StubScanUploadTransport { request, _ in
            let queryItems = URLComponents(
                url: request.url!,
                resolvingAgainstBaseURL: false
            )?.queryItems ?? []
            try require(
                queryItems.map(\.name) == ["run_reconstruction", "object_preset"],
                "Expected the one-box flow to send only its two options"
            )
            try require(
                queryItems.first(where: { $0.name == "object_preset" })?.value == "preview",
                "Expected the one-box flow to request the fast preset"
            )
            return (
                successPayload,
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )!
            )
        }
        _ = try await HTTPScanUploadClient(transport: objectBoxTransport).uploadScan(
            archiveURL: archiveURL,
            baseURL: URL(string: "http://127.0.0.1:8000/api")!,
            flow: .objectBox
        )
        try require(
            ReconstructionBackendEndpoint.pageURL(
                baseURL: URL(string: "http://192.168.1.10:8000")!,
                scanID: "abc"
            )?.absoluteString == "http://192.168.1.10:8000/#/scan/abc",
            "Expected the scan page link at the backend root"
        )
        try require(
            ReconstructionBackendEndpoint.pageURL(baseURL: URL(string: "http://example.com")!) == nil,
            "Expected no page link for a backend the app refuses to contact"
        )

        do {
            _ = try await client.uploadScan(
                archiveURL: archiveURL,
                baseURL: URL(string: "http://8.8.8.8:8000")!
            )
            throw ScanUploadVerificationError.assertionFailed("Expected public HTTP rejection")
        } catch ReconstructionJobClientError.insecureNonLocalURL {
            // Expected.
        }

        do {
            _ = try await client.uploadScan(
                archiveURL: archiveURL.deletingPathExtension().appendingPathExtension("mov"),
                baseURL: URL(string: "https://example.com")!
            )
            throw ScanUploadVerificationError.assertionFailed("Expected non-ZIP rejection")
        } catch ScanUploadClientError.archiveMustBeZip {
            // Expected.
        }

        let symlinkURL = archiveURL.deletingLastPathComponent()
            .appendingPathComponent("scanner-upload-link-\(UUID().uuidString).zip")
        try FileManager.default.createSymbolicLink(
            at: symlinkURL,
            withDestinationURL: archiveURL
        )
        defer {
            try? FileManager.default.removeItem(at: symlinkURL)
        }
        do {
            _ = try await client.uploadScan(
                archiveURL: symlinkURL,
                baseURL: URL(string: "https://example.com")!
            )
            throw ScanUploadVerificationError.assertionFailed("Expected archive symlink rejection")
        } catch ScanUploadClientError.archiveIsSymbolicLink {
            // Expected.
        }

        let failureTransport = StubScanUploadTransport { request, _ in
            let response = HTTPURLResponse(
                url: request.url!,
                statusCode: 413,
                httpVersion: nil,
                headerFields: nil
            )!
            return (Data(), response)
        }
        do {
            _ = try await HTTPScanUploadClient(transport: failureTransport).uploadScan(
                archiveURL: archiveURL,
                baseURL: URL(string: "https://example.com")!
            )
            throw ScanUploadVerificationError.assertionFailed("Expected upload HTTP failure")
        } catch ScanUploadClientError.httpStatus(413) {
            // Expected.
        }

        let delayedCapture = UploadBodyCapture()
        let delayedTransport = StubScanUploadTransport { _, bodyURL in
            await delayedCapture.record(bodyURL)
            try await Task.sleep(nanoseconds: 500_000_000)
            throw ScanUploadVerificationError.assertionFailed("Expected cancellation")
        }
        let cancelledTask = Task {
            try await HTTPScanUploadClient(transport: delayedTransport).uploadScan(
                archiveURL: archiveURL,
                baseURL: URL(string: "https://example.com")!
            )
        }
        try await Task.sleep(nanoseconds: 25_000_000)
        cancelledTask.cancel()
        do {
            _ = try await cancelledTask.value
            throw ScanUploadVerificationError.assertionFailed("Expected cancelled upload")
        } catch is CancellationError {
            // Expected.
        }
        if let bodyURL = await delayedCapture.bodyURL {
            try require(
                !FileManager.default.fileExists(atPath: bodyURL.path),
                "Expected multipart body cleanup after cancellation"
            )
        }

        let largeArchiveURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("scanner-upload-large-\(UUID().uuidString).zip")
        guard FileManager.default.createFile(atPath: largeArchiveURL.path, contents: nil) else {
            throw ScanUploadVerificationError.assertionFailed("Could not create large test archive")
        }
        let largeArchiveSize: UInt64 = 64 * 1024 * 1024
        let largeArchiveHandle = try FileHandle(forWritingTo: largeArchiveURL)
        try largeArchiveHandle.truncate(atOffset: largeArchiveSize)
        try largeArchiveHandle.close()
        defer {
            try? FileManager.default.removeItem(at: largeArchiveURL)
        }

        let existingBodies = try multipartBodyURLs()
        let unexpectedTransport = StubScanUploadTransport { _, _ in
            throw ScanUploadVerificationError.assertionFailed(
                "Cancelled multipart construction reached the transport"
            )
        }
        let constructionTask = Task {
            try await HTTPScanUploadClient(transport: unexpectedTransport).uploadScan(
                archiveURL: largeArchiveURL,
                baseURL: URL(string: "https://example.com")!
            )
        }
        var partialBodyURL: URL?
        for _ in 0..<500 {
            let newBodies = try multipartBodyURLs().subtracting(existingBodies)
            if let bodyURL = newBodies.first,
               let size = try? bodyURL.resourceValues(forKeys: [.fileSizeKey]).fileSize,
               size < Int(largeArchiveSize) {
                partialBodyURL = bodyURL
                break
            }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
        guard let partialBodyURL else {
            constructionTask.cancel()
            _ = try? await constructionTask.value
            throw ScanUploadVerificationError.assertionFailed(
                "Expected to observe multipart construction in progress"
            )
        }
        constructionTask.cancel()
        do {
            _ = try await constructionTask.value
            throw ScanUploadVerificationError.assertionFailed(
                "Expected multipart construction cancellation"
            )
        } catch is CancellationError {
            // Expected.
        }
        try require(
            !FileManager.default.fileExists(atPath: partialBodyURL.path),
            "Expected partial multipart cleanup after construction cancellation"
        )

        try await verifyResumableUploads()

        let memoryClient = InMemoryScanUploadClient { _, _ in job }
        let store = ScanUploadStore(client: memoryClient)
        await store.upload(
            archiveURL: archiveURL,
            baseURLString: "https://example.com"
        )
        try require(!store.isUploading, "Expected upload state to clear")
        try require(store.notice?.kind == .success, "Expected success notice")
        try require(
            store.notice?.message.contains("Check the Jobs tab") == true,
            "Expected processing-history handoff"
        )

        let boxStore = ScanUploadStore(client: memoryClient)
        await boxStore.upload(
            archiveURL: archiveURL,
            baseURLString: "https://example.com",
            flow: .objectBox
        )
        try require(boxStore.notice?.kind == .success, "Expected one-box success notice")
        try require(
            boxStore.notice?.pageURL?.absoluteString == "https://example.com/#/scan/uploaded-job",
            "Expected the one-box notice to link to the box page"
        )
        try require(store.notice?.pageURL == nil, "Expected no page link for the review flow")

        let failedJob = try JSONDecoder().decode(
            ReconstructionJob.self,
            from: Self.jobPayload(
                scanID: "failed-job",
                status: "failed",
                message: "Frame metadata count did not match."
            )
        )
        let rejectedStore = ScanUploadStore(
            client: InMemoryScanUploadClient { _, _ in failedJob }
        )
        await rejectedStore.upload(
            archiveURL: archiveURL,
            baseURLString: "https://example.com"
        )
        try require(rejectedStore.notice?.kind == .failure, "Expected rejected notice")
        try require(
            rejectedStore.notice?.message.contains("Frame metadata") == true,
            "Expected backend validation detail"
        )

        try await verifyAutoLock(archiveURL: archiveURL, job: job)

        print("Verified scan upload client contract")
    }

    private static func verifyResumableUploads() async throws {
        let part = 8 * 1024 * 1024
        var bytes = Data(count: 2 * part + 12_345)
        bytes.withUnsafeMutableBytes { arc4random_buf($0.baseAddress!, $0.count) }
        let archiveURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("scanner-resumable-\(UUID().uuidString).zip")
        try bytes.write(to: archiveURL)
        defer { try? FileManager.default.removeItem(at: archiveURL) }
        let earlierBodies = try multipartBodyURLs()

        func send(to computer: FakeComputer, delays: DelayCounter = DelayCounter()) async throws -> ReconstructionJob {
            try await HTTPScanUploadClient(transport: computer, retryDelay: { _ in await delays.add() })
                .uploadScan(
                    archiveURL: archiveURL,
                    baseURL: URL(string: "http://127.0.0.1:8000/api")!,
                    maskProfile: .objectForeground
                )
        }

        let calm = FakeComputer()
        let calmJob = try await send(to: calm)
        let calmLog = await calm.log
        try require(await calm.scans == [calmJob.scanID: bytes], "Expected the exact ZIP")
        try require(calmLog == ["open", "part", "part", "part", "finish"], "Unexpected requests \(calmLog)")
        try require(
            await calm.options == [
                "run_reconstruction": "true", "run_dense": "true", "run_openmvs": "true",
                "scope_mode": "auto_roi", "mask_profile": "object_foreground", "review_scope": "true",
            ],
            "Expected the options of a whole upload"
        )

        typealias Troubles = [String: [FakeComputer.Trouble]]
        let page = "<html>Sign in</html>"
        func always(_ troubles: FakeComputer.Trouble...) -> [FakeComputer.Trouble] {
            (0..<99).flatMap { _ in troubles }
        }

        // The parts become the scan. What happens on the way, and how many bytes may be sent in all.
        let stories: [(String, Troubles, Int)] = [
            ("drops in the middle", ["part": [.dropAfter(3_000_000), .dropAfter(5), .dropAfter(0)]], bytes.count),
            ("lost answers", ["part": [.loseAnswer, .loseAnswer]], bytes.count),
            ("offline for a while", [
                "part": [.offline, .offline, .offline], "resume": [.offline, .refuse(503), .offline],
            ], bytes.count),
            ("offline for minutes", [
                "part": [.dropAfter(9)], "resume": Array(always(.offline).prefix(25)),
            ], bytes.count),
            ("backend restarting", ["part": [.refuse(503)], "finish": [.refuse(502)]], bytes.count),
            ("another connection still open", ["part": [.dropAfter(7), .refuse(409)]], bytes.count),
            ("partial file gone", ["part": [.dropAfter(part), .dropAfter(9)], "resume": [.forgetUpload]], bytes.count + part),
            ("answer to finish lost", ["finish": [.loseAnswer, .offline]], bytes.count),
            // The scan exists although the answer to finish says nothing of the kind.
            ("answer to finish unreadable", ["finish": [.answer(200, page)]], bytes.count),
            ("error after the scan was made", ["finish": [.answer(500, "")]], bytes.count),
            ("offline while asking for the scan", [
                "finish": [.answer(500, "")], "delete": [.offline], "ask": [.offline, .refuse(503)],
            ], bytes.count),
            ("lost, then refused", ["finish": [.loseAnswer, .refuse(422)]], bytes.count),
            ("lost, then unknown", ["finish": [.loseAnswer, .refuse(404)], "resume": [.refuse(404)]], bytes.count),
        ]
        for (story, troubles, mostBytes) in stories {
            let computer = FakeComputer(troubles)
            let job = try await send(to: computer)
            let received = await computer.receivedBytes
            try require(await computer.scans == [job.scanID: bytes], "\(story): expected the exact ZIP, once")
            try require(await computer.wholeScans.isEmpty, "\(story): expected no second scan")
            try require(await computer.openUploadCount == 0, "\(story): expected no leftovers")
            try require(received <= mostBytes, "\(story): sent \(received) bytes")
        }

        // The app cannot use the answers and no scan exists: one whole request, as ever.
        var fallbacks: [(String, Troubles)] = []
        for code in [400, 401, 405, 411, 413, 415, 422, 429, 500, 501] {
            fallbacks.append(("open refused with \(code)", ["open": [.refuse(code)]]))
            fallbacks.append(("first part refused with \(code)", ["part": [.refuse(code)]]))
            fallbacks.append(("resume refused with \(code)", ["part": [.dropAfter(5)], "resume": [.refuse(code)]]))
            fallbacks.append(("finish refused with \(code)", ["finish": [.refuse(code)]]))
        }
        let odderFallbacks: [(String, Troubles)] = [
            ("no resumable uploads", ["open": [.refuse(404)]]),
            ("open unreadable", ["open": [.answer(200, page)]]),
            ("first part unreadable", ["part": [.answer(200, page)]]),
            ("later part refused", ["part": [.dropAfter(part), .refuse(500)]]),
            ("resume unreadable", ["part": [.dropAfter(5)], "resume": [.answer(200, page)]]),
            ("part answers a byte never sent", ["part": [.answerOffset(part + 1)]]),
            ("resume answers a byte never sent", ["part": [.dropAfter(5)], "resume": [.answerOffset(1 << 40)]]),
            ("negative offset", ["part": [.answerOffset(-1)]]),
            ("parts never accepted", ["part": always(.refuse(409))]),
            ("parts never stored", ["part": always(.dropAfter(0))]),
            ("parts answered but not stored", ["part": always(.answerOffset(0))]),
            ("partial file gone every time", [
                "part": always(.fine, .dropAfter(5)), "resume": always(.forgetUpload),
            ]),
            ("finish never accepted", ["finish": always(.refuse(409))]),
            ("offline while asking for the scan", [
                "finish": [.refuse(500)], "delete": [.offline, .loseAnswer], "ask": [.offline],
            ]),
            ("discarding fails too", ["part": [.refuse(500)], "delete": [.refuse(500)]]),
        ]
        for (story, troubles) in fallbacks + odderFallbacks {
            let computer = FakeComputer(troubles)
            let job = try await send(to: computer)
            let whole = await computer.wholeScans
            try require(job.scanID == "whole" && whole.count == 1, "\(story): expected one whole request")
            try requireWholeRequest(whole[0], archiveURL: archiveURL, bytes: bytes, story)
            try require(await computer.scans.isEmpty, "\(story): expected no second scan")
            try require(
                await computer.openUploadCount == (["open unreadable", "discarding fails too"].contains(story) ? 1 : 0),
                "\(story): expected the partial file to be removed"
            )
        }
        try require(try multipartBodyURLs() == earlierBodies, "Expected no copies of the ZIP to be left")

        // The whole request is sent once, and what it answers counts.
        let refusing = FakeComputer(["part": [.refuse(500)], "whole": [.refuse(413)]])
        do {
            _ = try await send(to: refusing)
            throw ScanUploadVerificationError.assertionFailed("Expected the whole request to be refused")
        } catch ScanUploadClientError.httpStatus(413) {
            try require(await refusing.log == ["open", "part", "delete", "whole"], "Expected one whole request")
        }

        // Nobody says whether the scan exists: an error, never a second scan.
        let silent: [(String, Troubles)] = [
            ("nothing readable", ["finish": [.answer(200, page)], "delete": [.answer(200, page)], "ask": [.answer(200, page)]]),
            ("cannot delete", ["finish": [.refuse(500)], "delete": [.refuse(405)]]),
            ("another upload deleted", ["finish": [.refuse(500)], "delete": [.answer(200, "{}")]]),
            ("cannot ask", ["finish": [.answer(500, "")], "ask": [.refuse(500)]]),
            ("gone from the network", [
                "finish": [.answer(500, "")], "delete": always(.offline),
            ]),
        ]
        for (story, troubles) in silent {
            let computer = FakeComputer(troubles)
            do {
                _ = try await send(to: computer)
                throw ScanUploadVerificationError.assertionFailed("\(story): expected an error")
            } catch is ScanUploadClientError {
                try require(await computer.wholeScans.isEmpty, "\(story): expected no second scan")
            }
        }

        // A full disk and an unreachable computer are reported at once.
        for (kind, count) in [("open", 1), ("part", 2)] {
            let full = FakeComputer([kind: [.refuse(507)]])
            do {
                _ = try await send(to: full)
                throw ScanUploadVerificationError.assertionFailed("Expected a full disk")
            } catch ScanUploadClientError.httpStatus(507) {
                try require(await full.log.count == count, "A full disk must not be tried again")
            }
        }
        let delays = DelayCounter()
        do {
            _ = try await send(to: FakeComputer(["open": [.offline]]), delays: delays)
            throw ScanUploadVerificationError.assertionFailed("Expected an unreachable computer")
        } catch is URLError {
            try require(await delays.count == 0, "An unreachable computer must not be waited for")
        }

        // A connection that never comes back ends with its error.
        let unreachable = FakeComputer(["part": always(.offline), "resume": always(.offline)])
        do {
            _ = try await send(to: unreachable, delays: delays)
            throw ScanUploadVerificationError.assertionFailed("Expected to give up")
        } catch is URLError {
            try require(await delays.count == 30, "Expected 30 attempts")
            try require(await unreachable.wholeScans.isEmpty, "Expected no whole request without a connection")
        }

        // Cancelling, while sending or while waiting, removes the partial file.
        for trouble in [FakeComputer.Trouble.hang, .offline] {
            let computer = FakeComputer(["part": [trouble]])
            let task = Task {
                try await HTTPScanUploadClient(transport: computer).uploadScan(
                    archiveURL: archiveURL, baseURL: URL(string: "http://127.0.0.1:8000/api")!
                )
            }
            while await !computer.log.contains("part") { try await Task.sleep(for: .milliseconds(5)) }
            task.cancel()
            do {
                _ = try await task.value
                throw ScanUploadVerificationError.assertionFailed("Expected cancellation")
            } catch is CancellationError {
                try require(await computer.log.last == "delete", "Expected the partial file to be removed")
                try require(await computer.openUploadCount == 0, "Expected no leftovers after cancelling")
                try require(await computer.wholeScans.isEmpty, "Expected no whole request after cancelling")
            }
        }
    }

    /// The one request this app has always sent, to the byte. Only the boundary is random.
    private static func requireWholeRequest(
        _ sent: (request: URLRequest, body: Data),
        archiveURL: URL,
        bytes: Data,
        _ story: String
    ) throws {
        let headers = sent.request.allHTTPHeaderFields ?? [:]
        let boundary = headers["Content-Type"]?.components(separatedBy: "boundary=").last ?? ""
        try require(boundary.hasPrefix("ScannerBoundary-"), "\(story): expected a boundary")
        try require(
            sent.request.url?.absoluteString == "http://127.0.0.1:8000/api/scans"
                + "?run_reconstruction=true&run_dense=true&run_openmvs=true"
                + "&scope_mode=auto_roi&mask_profile=object_foreground&review_scope=true",
            "\(story): unexpected address \(String(describing: sent.request.url))"
        )
        try require(
            sent.request.httpMethod == "POST" && sent.request.timeoutInterval == 600
                && sent.request.cachePolicy == .reloadIgnoringLocalCacheData,
            "\(story): unexpected request settings"
        )
        try require(
            headers == [
                "Accept": "application/json",
                "Content-Type": "multipart/form-data; boundary=\(boundary)",
                "Content-Length": String(sent.body.count),
            ],
            "\(story): unexpected headers \(headers)"
        )
        let start = "--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; "
            + "filename=\"\(archiveURL.lastPathComponent)\"\r\nContent-Type: application/zip\r\n\r\n"
        try require(
            sent.body == Data(start.utf8) + bytes + Data("\r\n--\(boundary)--\r\n".utf8),
            "\(story): unexpected body"
        )
    }

    /// The phone may lock itself again only when the last upload has ended.
    @MainActor
    private static func verifyAutoLock(archiveURL: URL, job: ReconstructionJob) async throws {
        var changes: [Bool] = []
        let pause = AutoLockPause { changes.append($0) }
        let gates = [Gate(), Gate()]
        let stores = gates.map { gate in
            ScanUploadStore(client: InMemoryScanUploadClient { _, _ in
                await gate.wait()
                return job
            }, autoLockPause: pause)
        }
        let uploads = stores.map { store in
            Task { await store.upload(archiveURL: archiveURL, baseURLString: "https://example.com") }
        }
        while !stores.allSatisfy(\.isUploading) { await Task.yield() }
        // A second tap does nothing, and does not end the pause of the first.
        await stores[0].upload(archiveURL: archiveURL, baseURLString: "https://example.com")
        try require(changes == [true], "Expected one pause for two uploads, got \(changes)")
        await gates[0].open()
        await uploads[0].value
        try require(changes == [true], "The first upload to end must not end the pause of the other")
        await gates[1].open()
        await uploads[1].value
        try require(changes == [true, false], "Expected the phone to lock itself again, got \(changes)")

        let failing = ScanUploadStore(
            client: InMemoryScanUploadClient { _, _ in throw URLError(.timedOut) },
            autoLockPause: pause
        )
        await failing.upload(archiveURL: archiveURL, baseURLString: "https://example.com")
        await failing.upload(archiveURL: archiveURL, baseURLString: "")
        try require(changes == [true, false, true, false], "Expected a failed upload to end its pause")
    }

    private static func jobPayload(scanID: String, status: String, message: String) -> Data {
        Data(
            """
            {
              "scan_id": "\(scanID)",
              "status": "\(status)",
              "stage": "finished",
              "message": "\(message)",
              "image_count": 12,
              "frame_count": 12,
              "outputs": {},
              "created_at": "2026-07-10T10:00:00+00:00",
              "updated_at": "2026-07-10T10:01:00+00:00",
              "finished_at": "2026-07-10T10:01:00+00:00"
            }
            """.utf8
        )
    }

    private static func require(
        _ condition: Bool,
        _ message: String
    ) throws {
        if !condition {
            throw ScanUploadVerificationError.assertionFailed(message)
        }
    }

    private static func multipartBodyURLs() throws -> Set<URL> {
        let temporaryDirectory = FileManager.default.temporaryDirectory
        return Set(
            try FileManager.default.contentsOfDirectory(
                at: temporaryDirectory,
                includingPropertiesForKeys: nil
            ).filter { $0.lastPathComponent.hasPrefix("scanner-upload-") }
        )
    }
}
