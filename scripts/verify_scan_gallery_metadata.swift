import Foundation

// From the repo root (macOS with Xcode's command-line tools):
// swiftc -parse-as-library ios/ScannerApp/ScanMetadataModels.swift ios/ScannerApp/ScanGalleryMetadata.swift \
//   scripts/verify_scan_gallery_metadata.swift -o /tmp/verify-scan-gallery
// /tmp/verify-scan-gallery [optional-path-to-object-session.json]

private enum GalleryVerificationError: Error {
    case failed(String)
}

@main
private enum VerifyScanGalleryMetadata {
    static func main() throws {
        let fileManager = FileManager.default
        let root = fileManager.temporaryDirectory
            .appendingPathComponent("scanner-gallery-verifier-\(UUID().uuidString)")
        try fileManager.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fileManager.removeItem(at: root) }

        func fixture(_ name: String, session: Data?) throws -> URL {
            let archive = root.appendingPathComponent(name).appendingPathExtension("zip")
            let metadata = archive.deletingPathExtension().appendingPathComponent("metadata")
            try fileManager.createDirectory(at: metadata, withIntermediateDirectories: true)
            if let session {
                try session.write(to: metadata.appendingPathComponent("session.json"))
            }
            return archive
        }

        func metadataURL(_ archive: URL, _ name: String) -> URL {
            archive.deletingPathExtension().appendingPathComponent("metadata")
                .appendingPathComponent(name)
        }

        let objectJSON = Data(#"{"scan_mode":"object_scan"}"#.utf8)
        let sceneJSON = Data(#"{"scan_mode":"scene_scan"}"#.utf8)
        let object = try fixture("object", session: objectJSON)
        try check(object, mode: .object, title: "Object", symbol: "cube.transparent", foreground: false)
        try Data("{}".utf8).write(to: metadataURL(object, "mask_authoring.json"))
        try check(object, mode: .object, title: "Object", symbol: "cube.transparent", foreground: true)
        print("PASS: Object label is independent of foreground alignment")

        let scene = try fixture("scene", session: sceneJSON)
        try check(scene, mode: .scene, title: "Scene", symbol: "building.2", foreground: false)
        try Data("{}".utf8).write(to: metadataURL(scene, "mask_authoring.json"))
        try check(scene, mode: .scene, title: "Scene", symbol: "building.2", foreground: false)
        print("PASS: Scene label and full-image alignment are preserved")

        let unknownSessions: [(String, Data?)] = [
            ("missing", nil),
            ("legacy", Data("{}".utf8)),
            ("null", Data(#"{"scan_mode":null}"#.utf8)),
            ("future", Data(#"{"scan_mode":"future_mode"}"#.utf8)),
            ("invalid", Data("not JSON".utf8)),
            ("wrong-type", Data(#"{"scan_mode":7}"#.utf8)),
            ("oversized", objectJSON + Data(repeating: 32, count: 65_536)),
        ]
        for (name, session) in unknownSessions {
            let archive = try fixture(name, session: session)
            try Data("{}".utf8).write(to: metadataURL(archive, "mask_authoring.json"))
            try check(archive, mode: nil, title: "Unknown mode", symbol: "questionmark.circle", foreground: false)
        }
        print("PASS: unavailable, invalid, unknown, and oversized metadata never claim Scene mode")

        let linkedSession = try fixture("linked-session", session: nil)
        try fileManager.createSymbolicLink(
            at: metadataURL(linkedSession, "session.json"),
            withDestinationURL: metadataURL(object, "session.json")
        )
        try check(linkedSession, mode: nil, title: "Unknown mode", symbol: "questionmark.circle", foreground: false)
        print("PASS: symbolic-link session metadata is not read")

        let unsafeMasks: [(String, Data?)] = [
            ("empty-mask", Data()),
            ("oversized-mask", Data(repeating: 32, count: 1_048_577)),
            ("linked-mask", nil),
        ]
        for (name, contents) in unsafeMasks {
            let archive = try fixture(name, session: objectJSON)
            let mask = metadataURL(archive, "mask_authoring.json")
            if let contents {
                try contents.write(to: mask)
            } else {
                try fileManager.createSymbolicLink(
                    at: mask,
                    withDestinationURL: metadataURL(object, "mask_authoring.json")
                )
            }
            try check(archive, mode: .object, title: "Object", symbol: "cube.transparent", foreground: false)
        }
        print("PASS: invalid mask files do not change capture labels or enable foreground alignment")

        if let sessionPath = CommandLine.arguments.dropFirst().first {
            let archive = try fixture("device-session", session: Data(contentsOf: URL(fileURLWithPath: sessionPath)))
            try check(archive, mode: .object, title: "Object", symbol: "cube.transparent", foreground: false)
            print("PASS: supplied device session displays Object with full-image alignment")
        }
        try checkLoader()
        print("All scan gallery metadata checks passed")
    }

    /// A reused row must always equal the row a fresh read would give.
    private static func checkLoader() throws {
        let fileManager = FileManager.default
        let root = fileManager.temporaryDirectory
            .appendingPathComponent("scanner-gallery-loader-\(UUID().uuidString)")
        defer { try? fileManager.removeItem(at: root) }
        var loader = ScanGalleryLoader(scanRootDirectory: root)
        try expectLoad(&loader, root, "missing folder", rows: 0, reads: 0)
        try fileManager.createDirectory(at: root, withIntermediateDirectories: true)
        try expectLoad(&loader, root, "empty folder", rows: 0, reads: 0)

        func archive(_ name: String) -> URL { root.appendingPathComponent("\(name).zip") }
        func metadata(_ name: String, _ file: String) -> URL {
            root.appendingPathComponent(name).appendingPathComponent("metadata").appendingPathComponent(file)
        }
        func addScan(_ name: String, mode: String) throws {
            try fileManager.createDirectory(
                at: metadata(name, ""), withIntermediateDirectories: true
            )
            try Data("{\"scan_mode\":\"\(mode)\"}".utf8).write(to: metadata(name, "session.json"))
            try Data("zip".utf8).write(to: archive(name))
        }
        for name in ["a", "b", "c"] { try addScan(name, mode: "object_scan") }
        try expectLoad(&loader, root, "first load", rows: 3, reads: 3)
        try expectLoad(&loader, root, "nothing changed", rows: 3, reads: 0)

        // Saving a mask writes the plan, then replaces the ZIP.
        try Data("{}".utf8).write(to: metadata("a", "mask_authoring.json"), options: .atomic)
        try expectLoad(&loader, root, "mask saved", rows: 3, reads: 1)
        guard loader.load().first(where: { $0.displayName == "a" })?.metadata.usesForegroundAlignment == true else {
            throw GalleryVerificationError.failed("mask saved: foreground alignment was not picked up")
        }
        try Data("new zip".utf8).write(to: archive("a"), options: .atomic)
        try expectLoad(&loader, root, "ZIP replaced", rows: 3, reads: 1)
        try fileManager.removeItem(at: metadata("a", "mask_authoring.json"))
        try expectLoad(&loader, root, "mask removed", rows: 3, reads: 1)

        // Same length, and the old modification date put back.
        let session = metadata("b", "session.json")
        let oldDate = try fileManager.attributesOfItem(atPath: session.path)[.modificationDate] as? Date
        Thread.sleep(forTimeInterval: 0.02)
        let handle = try FileHandle(forWritingTo: session)
        handle.write(Data(#"{"scan_mode":"scene_scan" }"#.utf8))
        try handle.close()
        try fileManager.setAttributes([.modificationDate: oldDate ?? Date()], ofItemAtPath: session.path)
        try expectLoad(&loader, root, "session edited in place", rows: 3, reads: 1)

        try fileManager.moveItem(at: archive("c"), to: archive("d"))
        try fileManager.moveItem(
            at: root.appendingPathComponent("c"), to: root.appendingPathComponent("d")
        )
        try expectLoad(&loader, root, "scan renamed", rows: 3, reads: 1)
        try fileManager.removeItem(at: root.appendingPathComponent("d"))
        try expectLoad(&loader, root, "scan folder deleted", rows: 3, reads: 1)
        try fileManager.removeItem(at: archive("d"))
        try expectLoad(&loader, root, "ZIP deleted", rows: 2, reads: 0)
        try addScan("d", mode: "scene_scan")
        try expectLoad(&loader, root, "deleted name used again", rows: 3, reads: 1)

        // Scans without a known mode are never reused, so they recover.
        try Data(#"{"scan_mo"#.utf8).write(to: metadata("d", "session.json"))
        try expectLoad(&loader, root, "half-written session", rows: 3, reads: 1)
        try expectLoad(&loader, root, "half-written session again", rows: 3, reads: 1)
        try addScan("d", mode: "object_scan")
        try expectLoad(&loader, root, "session completed", rows: 3, reads: 1)
        try expectLoad(&loader, root, "completed session reused", rows: 3, reads: 0)

        try fileManager.removeItem(at: root)
        try expectLoad(&loader, root, "folder deleted", rows: 0, reads: 0)
        print("PASS: gallery rows are reused only while their files are unchanged")
    }

    private static func expectLoad(
        _ loader: inout ScanGalleryLoader,
        _ root: URL,
        _ step: String,
        rows: Int,
        reads: Int
    ) throws {
        let items = loader.load()
        var fresh = ScanGalleryLoader(scanRootDirectory: root)
        let byName = { (left: ScanGalleryItem, right: ScanGalleryItem) in left.displayName < right.displayName }
        guard items.sorted(by: byName) == fresh.load().sorted(by: byName),
              items.count == rows,
              loader.lastReadCount == reads else {
            throw GalleryVerificationError.failed(
                "\(step): expected \(rows) rows and \(reads) reads; "
                    + "got \(items.count) rows and \(loader.lastReadCount) reads, or a stale row"
            )
        }
    }

    private static func check(
        _ archive: URL,
        mode: ScanMode?,
        title: String,
        symbol: String,
        foreground: Bool
    ) throws {
        let metadata = ScanGalleryMetadata.load(for: archive)
        guard metadata.captureMode == mode,
              metadata.captureModeTitle == title,
              metadata.captureModeSymbol == symbol,
              metadata.usesForegroundAlignment == foreground else {
            throw GalleryVerificationError.failed(
                "\(archive.lastPathComponent): expected \(title), foreground=\(foreground); "
                    + "got \(metadata.captureModeTitle), foreground=\(metadata.usesForegroundAlignment)"
            )
        }
    }
}
