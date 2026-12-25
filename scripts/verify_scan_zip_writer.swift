import Foundation

private struct MaskAuthoringFixture: Encodable {
    let schemaVersion = "1.0"
    var revision = 1
    var note = ""

    enum CodingKeys: String, CodingKey {
        case schemaVersion = "schema_version"
        case revision
        case note
    }
}

@main
struct VerifyScanZipWriter {
    static func main() throws {
        let fileManager = FileManager.default
        let root = URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true)
            .appendingPathComponent("scanner_zip_writer_\(UUID().uuidString)", isDirectory: true)
        let scanId = "scan_zip_writer_test"
        let writer = ScanPackageWriter(rootDirectory: root, fileManager: fileManager)

        defer {
            try? fileManager.removeItem(at: root)
        }

        let scanDirectory = try writer.createNewScanFolder(scanId: scanId)
        var duplicateRejected = false
        do {
            _ = try writer.createNewScanFolder(scanId: scanId)
        } catch {
            duplicateRejected = true
        }
        precondition(duplicateRejected, "A new capture must not reuse an existing scan folder")
        let nestedDirectory = scanDirectory
            .appendingPathComponent("metadata", isDirectory: true)
            .appendingPathComponent("nested", isDirectory: true)
        try fileManager.createDirectory(at: nestedDirectory, withIntermediateDirectories: true)
        try fileManager.createDirectory(
            at: scanDirectory.appendingPathComponent("arkit/empty", isDirectory: true),
            withIntermediateDirectories: true
        )

        try Data(#"{"scan_id":"scan_zip_writer_test"}"#.utf8).write(
            to: scanDirectory.appendingPathComponent("metadata/session.json")
        )
        try Data("hello scanner\n".utf8).write(
            to: nestedDirectory.appendingPathComponent("notes.txt")
        )
        let maskData = Data([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x01])
        let maskURL = try writer.saveCaptureMask(
            maskData,
            forImagePath: "images/frame_000001.jpg",
            in: scanDirectory
        )
        assert(maskURL.lastPathComponent == "frame_000001.jpg.png")
        do {
            _ = try writer.saveCaptureMask(
                maskData + Data([0x02]),
                forImagePath: "images/frame_000001.jpg",
                in: scanDirectory
            )
            assertionFailure("Expected an existing capture mask to reject overwrite")
        } catch ScanPackageWriterError.captureMaskAlreadyExists(let existingURL) {
            assert(existingURL == maskURL)
        }
        let storedMaskData = try Data(contentsOf: maskURL)
        assert(storedMaskData == maskData)
        let authoringURL = try writer.saveMaskAuthoringPlan(
            MaskAuthoringFixture(),
            in: scanDirectory
        )
        assert(authoringURL.lastPathComponent == "mask_authoring.json")
        let authoringObject = try JSONSerialization.jsonObject(
            with: Data(contentsOf: authoringURL)
        ) as? [String: Any]
        assert(authoringObject?["schema_version"] as? String == "1.0")

        var largeData = Data()
        for index in 0..<(2 * 1024 * 1024 + 17) {
            largeData.append(UInt8(index % 251))
        }
        try largeData.write(to: scanDirectory.appendingPathComponent("video/scan.mov"))

        try Data().write(to: scanDirectory.appendingPathComponent("metadata/empty.json"))

        let zipURL = try writer.zipScanFolder(at: scanDirectory)
        try validateWithPythonZipfile(zipURL)
        let originalArchive = try Data(contentsOf: zipURL)
        try Data("updated scanner notes\n".utf8).write(
            to: nestedDirectory.appendingPathComponent("notes.txt")
        )
        let failingPublisher = ScanPackageWriter(rootDirectory: root, publishArchive: { temporary, destination in
            precondition(fileManager.fileExists(atPath: temporary.path))
            precondition(destination == zipURL)
            let existingArchive = try Data(contentsOf: destination)
            precondition(existingArchive == originalArchive)
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(EIO))
        })
        var publishRejected = false
        do {
            _ = try failingPublisher.zipScanFolder(at: scanDirectory)
        } catch {
            publishRejected = true
        }
        precondition(publishRejected, "The injected publication failure must reach the caller")
        let preservedArchive = try Data(contentsOf: zipURL)
        precondition(preservedArchive == originalArchive, "Failed replacement must preserve the original ZIP")
        let leftovers = try fileManager.contentsOfDirectory(atPath: root.path)
        precondition(!leftovers.contains(where: { $0.hasSuffix(".tmp") }))

        _ = try writer.zipScanFolder(at: scanDirectory)
        let updatedArchive = try Data(contentsOf: zipURL)
        precondition(updatedArchive != originalArchive, "Successful replacement must publish the new ZIP")
        try validateWithPythonZipfile(zipURL)
        try verifyDraftUpdates(root: root, scanDirectory: scanDirectory, zipURL: zipURL)
        print("Verified scan ZIP: \(zipURL.path)")
    }

    /// Saving a mask draft changes one small file, so the ZIP is updated in place of being
    /// rebuilt; anything unexpected must give exactly the ZIP a full rebuild gives.
    private static func verifyDraftUpdates(root: URL, scanDirectory: URL, zipURL: URL) throws {
        let fileManager = FileManager.default
        #if canImport(Darwin)
        let writer = ScanPackageWriter(rootDirectory: root)
        #else
        let writer = ScanPackageWriter(
            rootDirectory: root,
            cloneArchive: { try FileManager.default.copyItem(at: $0, to: $1) }
        )
        #endif
        let planURL = scanDirectory.appendingPathComponent("metadata/mask_authoring.json")
        let planEntry = "scan_zip_writer_test/metadata/mask_authoring.json"
        let photoURL = scanDirectory.appendingPathComponent("images/frame_000001.jpg")

        func save(_ revision: Int, note: String = "", with writer: ScanPackageWriter) throws -> Data {
            let plan = MaskAuthoringFixture(revision: revision, note: note)
            let url = try writer.saveMaskAuthoringPlan(plan, in: scanDirectory)
            let updated = try writer.updateScanZip(at: scanDirectory, changedFile: url)
            precondition(updated == zipURL)
            try validateWithPythonZipfile(zipURL)
            return try Data(contentsOf: zipURL)
        }
        func rebuilt() throws -> Data {
            _ = try writer.zipScanFolder(at: scanDirectory)
            return try Data(contentsOf: zipURL)
        }

        // First draft: no earlier plan in the ZIP. Everything before it stays untouched.
        try fileManager.removeItem(at: planURL)
        let withoutPlan = try rebuilt()
        let first = try save(1, with: writer)
        try requireLastEntry(planEntry, matches: planURL, in: zipURL)
        let video = withoutPlan.range(of: Data("scan_zip_writer_test/video/scan.mov".utf8))!
        precondition(first.prefix(video.upperBound + 1024) == withoutPlan.prefix(video.upperBound + 1024))

        // Repeated drafts replace the last one, longer or shorter, without growing the ZIP.
        let longer = try save(2, note: String(repeating: "x", count: 5000), with: writer)
        precondition(longer.count > first.count)
        for revision in 3..<9 {
            let repeated = try save(revision, with: writer)
            precondition(repeated.count == first.count)
            try requireLastEntry(planEntry, matches: planURL, in: zipURL)
        }

        // A plan already inside a rebuilt ZIP is replaced too.
        _ = try rebuilt()
        _ = try save(9, with: writer)
        try requireLastEntry(planEntry, matches: planURL, in: zipURL)

        // Each of these must fall back to a full rebuild.
        let good = try Data(contentsOf: zipURL)
        var badLocalHeader = good
        badLocalHeader[4] ^= 0xff
        var badDirectory = good
        badDirectory[good.count - 30] ^= 0xff
        var badEnd = good
        badEnd[good.count - 5] ^= 0xff
        let damaged: [(String, Data?)] = [
            ("missing", nil),
            ("empty", Data()),
            ("truncated", good.prefix(good.count / 2)),
            ("missing last byte", good.dropLast()),
            ("trailing byte", good + Data([0])),
            ("not a ZIP", Data(repeating: 0xff, count: 4096)),
            ("zero-filled", Data(count: good.count)),
            ("local header", badLocalHeader),
            ("central directory", badDirectory),
            ("end record", badEnd)
        ]
        for (name, contents) in damaged {
            try fileManager.removeItem(at: zipURL)
            try contents?.write(to: zipURL)
            let updated = try save(10, with: writer)
            let expected = try rebuilt()
            precondition(updated == expected, "Not rebuilt: \(name)")
        }

        func requireRebuild(_ name: String, after change: () throws -> Void) throws {
            _ = try rebuilt()
            try change()
            let updated = try save(11, with: writer)
            let expected = try rebuilt()
            precondition(updated == expected, "Not rebuilt: \(name)")
        }
        try requireRebuild("added photo") { try Data("photo".utf8).write(to: photoURL) }
        try requireRebuild("resized photo") { try Data("photo 2".utf8).write(to: photoURL) }
        try requireRebuild("same-size edit") {
            try Data("photo 3".utf8).write(to: photoURL)
            try fileManager.setAttributes(
                [.modificationDate: Date().addingTimeInterval(5)],
                ofItemAtPath: photoURL.path
            )
        }
        try requireRebuild("removed photo") { try fileManager.removeItem(at: photoURL) }

        let cannotClone = ScanPackageWriter(rootDirectory: root, cloneArchive: { _, _ in
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(ENOTSUP))
        })
        let withoutClone = try save(12, with: cannotClone)
        let expected = try rebuilt()
        precondition(withoutClone == expected)

        // If nothing can be published, the previous ZIP survives and nothing is left behind.
        let cannotPublish = ScanPackageWriter(rootDirectory: root, publishArchive: { _, _ in
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(ENOSPC))
        })
        var failed = false
        do {
            _ = try save(13, with: cannotPublish)
        } catch {
            failed = true
        }
        precondition(failed)
        let preserved = try Data(contentsOf: zipURL)
        precondition(preserved == withoutClone)
        let leftovers = try fileManager.contentsOfDirectory(atPath: root.path)
        precondition(!leftovers.contains(where: { $0.hasSuffix(".tmp") }))
    }

    private static func requireLastEntry(_ name: String, matches file: URL, in zipURL: URL) throws {
        try runPython(
            """
            import sys, zipfile
            with zipfile.ZipFile(sys.argv[1]) as zf:
                names = zf.namelist()
                assert names[-1] == sys.argv[2] and names.count(sys.argv[2]) == 1, names
                assert zf.read(sys.argv[2]) == open(sys.argv[3], 'rb').read()
            """,
            [zipURL.path, name, file.path]
        )
    }

    private static func validateWithPythonZipfile(_ zipURL: URL) throws {
        try runPython(
            """
            import sys, zipfile
            archive = sys.argv[1]
            with zipfile.ZipFile(archive) as zf:
                bad = zf.testzip()
                assert bad is None, bad
                names = set(zf.namelist())
                required = {
                    'scan_zip_writer_test/',
                    'scan_zip_writer_test/metadata/session.json',
                    'scan_zip_writer_test/metadata/nested/notes.txt',
                    'scan_zip_writer_test/arkit/empty/',
                    'scan_zip_writer_test/video/scan.mov',
                    'scan_zip_writer_test/masks/capture/frame_000001.jpg.png',
                    'scan_zip_writer_test/metadata/mask_authoring.json',
                    'scan_zip_writer_test/metadata/empty.json',
                }
                missing = required - names
                assert not missing, sorted(missing)
                assert zf.getinfo('scan_zip_writer_test/video/scan.mov').file_size == 2 * 1024 * 1024 + 17
            """,
            [zipURL.path]
        )
    }

    private static func runPython(_ script: String, _ arguments: [String]) throws {
        let python = Process()
        python.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        python.arguments = ["-c", script] + arguments
        try python.run()
        python.waitUntilExit()

        if python.terminationStatus != 0 {
            throw NSError(
                domain: "VerifyScanZipWriter",
                code: Int(python.terminationStatus),
                userInfo: [NSLocalizedDescriptionKey: "Python zipfile validation failed"]
            )
        }
    }
}
