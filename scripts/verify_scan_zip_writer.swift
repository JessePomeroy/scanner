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
        if CommandLine.arguments.count == 3 {
            try runChild(CommandLine.arguments[1], path: CommandLine.arguments[2])
            return
        }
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
        precondition(maskURL.lastPathComponent == "frame_000001.jpg.png")
        do {
            _ = try writer.saveCaptureMask(
                maskData + Data([0x02]),
                forImagePath: "images/frame_000001.jpg",
                in: scanDirectory
            )
            assertionFailure("Expected an existing capture mask to reject overwrite")
        } catch ScanPackageWriterError.captureMaskAlreadyExists(let existingURL) {
            precondition(existingURL == maskURL)
        }
        let storedMaskData = try Data(contentsOf: maskURL)
        precondition(storedMaskData == maskData)
        let authoringURL = try writer.saveMaskAuthoringPlan(
            MaskAuthoringFixture(),
            in: scanDirectory
        )
        precondition(authoringURL.lastPathComponent == "mask_authoring.json")
        let authoringObject = try JSONSerialization.jsonObject(
            with: Data(contentsOf: authoringURL)
        ) as? [String: Any]
        precondition(authoringObject?["schema_version"] as? String == "1.0")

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
        try verifyFallbackWriter(root: root, scanDirectory: scanDirectory, zipURL: zipURL)
        try verifyInterruptedWrites(root: root, scanDirectory: scanDirectory, zipURL: zipURL)
        try verifyFullDisk(root: root, scanDirectory: scanDirectory)
        try reportSpeed(root: root)
        print("Verified scan ZIP: \(zipURL.path)")
    }

    /// Saving a mask draft changes one small file, so the ZIP is updated in place of being
    /// rebuilt; anything unexpected must give exactly the ZIP a full rebuild gives.
    private static func verifyDraftUpdates(root: URL, scanDirectory: URL, zipURL: URL) throws {
        let fileManager = FileManager.default
        let writer = draftWriter(root: root)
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
        // Silent damage: every size and header is right, only the photo's own bytes differ.
        var badPhotoBytes = good
        badPhotoBytes[good.range(of: Data("/video/scan.mov".utf8))!.upperBound + 1_000_000] ^= 0x01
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
            ("end record", badEnd),
            ("photo bytes", badPhotoBytes)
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

    /// A ZIP that cannot be made, or that does not read back, is written the older way.
    private static func verifyFallbackWriter(root: URL, scanDirectory: URL, zipURL: URL) throws {
        let fileManager = FileManager.default
        let writer = ScanPackageWriter(rootDirectory: root)
        let noteURL = scanDirectory.appendingPathComponent("metadata/zip_fallback.json")
        let damage: [(String, (URL) throws -> Void)] = [
            ("check refuses", { _ in
                throw NSError(domain: "Verify", code: 7)
            }),
            ("damaged photo", { url in
                try changeByte(in: url, after: "/video/scan.mov", by: 1_000_000)
                try ScanPackageWriter.checkFinishedArchive(url)
            }),
            ("damaged header", { url in
                try changeByte(in: url, after: "/video/", by: -20)
                try ScanPackageWriter.checkFinishedArchive(url)
            }),
            ("cut short", { url in
                let file = try FileHandle(forWritingTo: url)
                try file.truncate(atOffset: file.seekToEnd() - 100)
                try file.close()
                try ScanPackageWriter.checkFinishedArchive(url)
            })
        ]
        for (name, check) in damage {
            precondition(!fileManager.fileExists(atPath: noteURL.path))
            _ = try ScanPackageWriter(rootDirectory: root, checkArchive: check)
                .zipScanFolder(at: scanDirectory)
            try validateWithPythonZipfile(zipURL)
            let older = try Data(contentsOf: zipURL)
            precondition(
                older.range(of: Data("scan_zip_writer_test/metadata/zip_fallback.json".utf8)) != nil,
                "The scan does not say its ZIP was written the older way: \(name)"
            )
            // Same folder, so both ways of writing must give the same bytes.
            _ = try writer.zipScanFolder(at: scanDirectory)
            let normal = try Data(contentsOf: zipURL)
            precondition(older == normal, "The older way gave different bytes: \(name)")
            try fileManager.removeItem(at: noteURL)
        }

        // Neither way can store a file over 4 GiB: same error as ever, previous ZIP kept.
        _ = try writer.zipScanFolder(at: scanDirectory)
        let previous = try Data(contentsOf: zipURL)
        let hugeURL = scanDirectory.appendingPathComponent("video/huge.mov")
        precondition(fileManager.createFile(atPath: hugeURL.path, contents: nil))
        let huge = try FileHandle(forWritingTo: hugeURL)
        try huge.truncate(atOffset: 1 << 32)
        try huge.close()
        var refused = false
        do {
            _ = try writer.zipScanFolder(at: scanDirectory)
        } catch ScanPackageWriterError.unsupportedLargeFile {
            refused = true
        }
        try fileManager.removeItem(at: hugeURL)
        precondition(refused)
        try requireUntouched(zipURL, previous, root: root)
        precondition(!fileManager.fileExists(atPath: noteURL.path))
    }

    /// The published ZIP must be whole whatever happens while its replacement is written.
    private static func verifyInterruptedWrites(root: URL, scanDirectory: URL, zipURL: URL) throws {
        let fileManager = FileManager.default
        let writer = ScanPackageWriter(rootDirectory: root)
        _ = try writer.zipScanFolder(at: scanDirectory)

        // The app is killed.
        var interrupted = 0
        for mode in ["zip", "draft"] {
            for attempt in 0..<12 {
                let child = try startChild([mode, scanDirectory.path])
                usleep(useconds_t(60_000 + attempt * 7_000))
                kill(child.processIdentifier, SIGKILL)
                child.waitUntilExit()
                try validateWithPythonZipfile(zipURL)
                for name in try fileManager.contentsOfDirectory(atPath: root.path)
                where name.hasSuffix(".tmp") {
                    interrupted += 1
                    try fileManager.removeItem(at: root.appendingPathComponent(name))
                }
            }
        }
        print("Killed 24 times, \(interrupted) of them partway through a ZIP")

        // Files are edited, cut short and extended while they are being zipped.
        let changing = scanDirectory.appendingPathComponent("images/changing.jpg")
        try Data(count: 1_000_000).write(to: changing)
        let child = try startChild(["change", changing.path])
        for _ in 0..<30 {
            _ = try writer.zipScanFolder(at: scanDirectory)
            try validateWithPythonZipfile(zipURL)
        }
        precondition(child.isRunning)
        kill(child.processIdentifier, SIGKILL)
        child.waitUntilExit()
        try fileManager.removeItem(at: changing)

        // A photo that disappears is an error, as ever; the ZIP must not quietly lack it.
        let noteURL = scanDirectory.appendingPathComponent("metadata/zip_fallback.json")
        try fileManager.createSymbolicLink(
            at: changing,
            withDestinationURL: root.appendingPathComponent("gone.jpg")
        )
        let beforeMissing = try Data(contentsOf: zipURL)
        var missingReported = false
        do {
            _ = try writer.zipScanFolder(at: scanDirectory)
        } catch {
            missingReported = true
        }
        precondition(missingReported, "A missing photo must reach the caller")
        try requireUntouched(zipURL, beforeMissing, root: root)
        try fileManager.removeItem(at: changing)
        let vanishing = try startChild(["vanish", changing.path])
        var vanished = 0
        for _ in 0..<60 {
            do {
                _ = try writer.zipScanFolder(at: scanDirectory)
            } catch {
                vanished += 1
            }
            precondition(!fileManager.fileExists(atPath: noteURL.path), "Rewrote the ZIP without a photo")
        }
        precondition(vanishing.isRunning)
        kill(vanishing.processIdentifier, SIGKILL)
        vanishing.waitUntilExit()
        try? fileManager.removeItem(at: changing)
        print("A photo disappeared during \(vanished) of 60 ZIPs")

        // Every write past the first megabyte fails.
        _ = try writer.zipScanFolder(at: scanDirectory)
        let previous = try Data(contentsOf: zipURL)
        let limited = try startChild(["once", scanDirectory.path], shellPrefix: "trap '' XFSZ; ulimit -f 1000;")
        limited.waitUntilExit()
        precondition(limited.terminationStatus == 3, "A failing write must reach the caller")
        try requireUntouched(zipURL, previous, root: root)
        try? fileManager.removeItem(at: noteURL)
    }

    /// Runs on a small real volume: a disk image on a Mac, or SCANNER_SMALL_VOLUME.
    private static func verifyFullDisk(root: URL, scanDirectory: URL) throws {
        let fileManager = FileManager.default
        let image = root.appendingPathComponent("small.dmg").path
        let mount = root.appendingPathComponent("small", isDirectory: true)
        var volume = ProcessInfo.processInfo.environment["SCANNER_SMALL_VOLUME"]
            .map { URL(fileURLWithPath: $0, isDirectory: true) }
        if volume == nil, fileManager.isExecutableFile(atPath: "/usr/bin/hdiutil") {
            try fileManager.createDirectory(at: mount, withIntermediateDirectories: true)
            if try run("/usr/bin/hdiutil", ["create", "-quiet", "-size", "24m", "-fs", "HFS+", image]) == 0,
               try run("/usr/bin/hdiutil", ["attach", "-quiet", "-nobrowse", "-mountpoint", mount.path, image]) == 0 {
                volume = mount
            }
        }
        guard let volume else {
            print("Full disk: skipped, no small volume here")
            return
        }
        defer {
            if volume == mount {
                _ = try? run("/usr/bin/hdiutil", ["detach", "-quiet", "-force", mount.path])
            }
        }

        let scan = volume.appendingPathComponent(scanDirectory.lastPathComponent, isDirectory: true)
        try fileManager.copyItem(at: scanDirectory, to: scan)
        // This volume cannot clone, so a draft also exercises the full rebuild.
        let writer = ScanPackageWriter(rootDirectory: volume)
        let zipURL = try writer.zipScanFolder(at: scan)
        let planURL = scan.appendingPathComponent("metadata/mask_authoring.json")
        _ = try writer.updateScanZip(at: scan, changedFile: planURL)
        try validateWithPythonZipfile(zipURL)
        let previous = try Data(contentsOf: zipURL)

        let fillerURL = volume.appendingPathComponent("filler")
        precondition(fileManager.createFile(atPath: fillerURL.path, contents: nil))
        let filler = try FileHandle(forWritingTo: fillerURL)
        var filled: UInt64 = 0
        while (try? filler.write(contentsOf: Data(count: 64 * 1024))) != nil {
            filled += 64 * 1024
        }
        try filler.truncate(atOffset: filled - 1024 * 1024)
        try filler.synchronize()
        try filler.close()

        for attempt in ["zip", "draft"] {
            var message: String?
            do {
                _ = attempt == "zip"
                    ? try writer.zipScanFolder(at: scan)
                    : try writer.updateScanZip(at: scan, changedFile: planURL)
            } catch {
                message = error.localizedDescription
            }
            precondition(message != nil, "A full disk must reach the caller")
            print("Full disk, \(attempt): \(message ?? "")")
            try requireUntouched(zipURL, previous, root: volume)
            precondition(
                !fileManager.fileExists(atPath: scan.appendingPathComponent("metadata/zip_fallback.json").path),
                "A full disk must not be tried twice"
            )
        }
        try fileManager.removeItem(at: fillerURL)
        _ = try writer.zipScanFolder(at: scan)
        try validateWithPythonZipfile(zipURL)
        try fileManager.removeItem(at: scan)
    }

    /// This build is unoptimized, which slows only the older way; the app ships optimized.
    private static func reportSpeed(root: URL) throws {
        let writer = draftWriter(root: root)
        let scan = try writer.createNewScanFolder(scanId: "speed")
        var noise = Data(count: 1 << 20)
        for index in noise.indices { noise[index] = UInt8.random(in: 0...255) }
        for photo in 0..<128 {
            noise[0] = UInt8(photo)
            try noise.write(to: scan.appendingPathComponent("images/\(photo).jpg"))
        }
        func milliseconds(_ work: () throws -> Void) rethrows -> Double {
            let start = DispatchTime.now().uptimeNanoseconds
            try work()
            return Double(DispatchTime.now().uptimeNanoseconds - start) / 1_000_000
        }
        var zipURL = scan
        let full = try milliseconds { zipURL = try writer.zipScanFolder(at: scan) }
        let check = try milliseconds { try ScanPackageWriter.checkFinishedArchive(zipURL) }
        let draft = try milliseconds {
            let plan = try writer.saveMaskAuthoringPlan(MaskAuthoringFixture(), in: scan)
            _ = try writer.updateScanZip(at: scan, changedFile: plan)
        }
        print(String(
            format: "TIMING 128 MB scan: ZIP %.0f ms (its check %.0f ms), draft save %.0f ms",
            full, check, draft
        ))
    }

    private static func draftWriter(root: URL) -> ScanPackageWriter {
        #if canImport(Darwin)
        return ScanPackageWriter(rootDirectory: root)
        #else
        return ScanPackageWriter(
            rootDirectory: root,
            cloneArchive: { try FileManager.default.copyItem(at: $0, to: $1) }
        )
        #endif
    }

    private static func startChild(_ arguments: [String], shellPrefix: String = "") throws -> Process {
        let child = Process()
        child.executableURL = URL(fileURLWithPath: "/bin/sh")
        child.arguments = ["-c", "\(shellPrefix) exec \"$0\" \"$@\"", CommandLine.arguments[0]] + arguments
        try child.run()
        return child
    }

    private static func runChild(_ mode: String, path: String) throws {
        let url = URL(fileURLWithPath: path)
        let writer = draftWriter(root: url.deletingLastPathComponent())
        var step: UInt64 = 0
        while true {
            step += 1
            switch mode {
            case "zip":
                _ = try writer.zipScanFolder(at: url)
            case "draft":
                let plan = MaskAuthoringFixture(revision: Int(step))
                let saved = try writer.saveMaskAuthoringPlan(plan, in: url)
                _ = try writer.updateScanZip(at: url, changedFile: saved)
            case "change":
                let file = try FileHandle(forUpdating: url)
                try file.truncate(atOffset: step % 3 == 0 ? 10_000 : 1_000_000 + step % 7 * 100_000)
                try file.seek(toOffset: step % 5 * 1_000)
                try file.write(contentsOf: Data(repeating: UInt8(step % 256), count: 300_000))
                try file.close()
            case "vanish":
                try Data(count: 1_000).write(to: url)
                usleep(200)
                try FileManager.default.removeItem(at: url)
            default:
                do {
                    _ = try writer.zipScanFolder(at: url)
                    exit(0)
                } catch {
                    exit(3)
                }
            }
        }
    }

    private static func changeByte(in url: URL, after marker: String, by distance: Int) throws {
        var contents = try Data(contentsOf: url)
        contents[contents.range(of: Data(marker.utf8))!.upperBound + distance] ^= 0x01
        try contents.write(to: url)
    }

    private static func requireUntouched(_ zipURL: URL, _ previous: Data, root: URL) throws {
        let current = try Data(contentsOf: zipURL)
        precondition(current == previous, "The previous ZIP must survive")
        let names = try FileManager.default.contentsOfDirectory(atPath: root.path)
        precondition(!names.contains(where: { $0.hasSuffix(".tmp") }), "A partial ZIP was left behind")
    }

    private static func run(_ tool: String, _ arguments: [String]) throws -> Int32 {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: tool)
        process.arguments = arguments
        try process.run()
        process.waitUntilExit()
        return process.terminationStatus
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
