import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

struct ScanGalleryMetadata: Equatable {
    let captureMode: ScanMode?
    let usesForegroundAlignment: Bool

    var captureModeTitle: String {
        captureMode?.title ?? "Unknown mode"
    }

    var captureModeSymbol: String {
        switch captureMode {
        case .object: return "cube.transparent"
        case .scene: return "building.2"
        case nil: return "questionmark.circle"
        }
    }

    static func load(for archiveURL: URL) -> Self {
        load(files: ScanGalleryFiles(archiveURL: archiveURL))
    }

    fileprivate static func load(files: ScanGalleryFiles) -> Self {
        guard let sessionFile = files.session,
              sessionFile.isRegularFile,
              (1...65_536).contains(sessionFile.size),
              let data = try? Data(contentsOf: files.sessionURL, options: [.mappedIfSafe]),
              let session = try? JSONDecoder().decode(SessionMetadata.self, from: data)
        else {
            return Self(captureMode: nil, usesForegroundAlignment: false)
        }

        let mode = session.scanMode.flatMap(ScanMode.init(rawValue:))
        // An Object capture can still use full-image alignment when it has no
        // mask draft. That reconstruction choice must not relabel the capture.
        return Self(
            captureMode: mode,
            usesForegroundAlignment: mode == .object && files.hasSafeMaskAuthoringPlan
        )
    }

    private struct SessionMetadata: Decodable {
        let scanMode: String?

        enum CodingKeys: String, CodingKey {
            case scanMode = "scan_mode"
        }
    }
}

struct ScanGalleryItem: Identifiable, Equatable {
    let id: URL
    let url: URL
    let displayName: String
    let createdAt: Date?
    let fileSizeBytes: Int64?
    let hasEditableFolder: Bool
    let metadata: ScanGalleryMetadata
}

/// Lists the scan ZIPs, rereading a scan's metadata only when one of its files changed.
struct ScanGalleryLoader {
    private let scanRootDirectory: URL
    private let fileManager: FileManager
    private var cache: [URL: (files: ScanGalleryFiles, item: ScanGalleryItem)] = [:]
    /// How many scans the last `load()` had to read instead of reusing.
    private(set) var lastReadCount = 0

    init(scanRootDirectory: URL, fileManager: FileManager = .default) {
        self.scanRootDirectory = scanRootDirectory
        self.fileManager = fileManager
    }

    mutating func load() -> [ScanGalleryItem] {
        let previous = cache
        cache = [:]
        lastReadCount = 0
        guard let urls = try? fileManager.contentsOfDirectory(
            at: scanRootDirectory,
            includingPropertiesForKeys: [],
            options: [.skipsHiddenFiles]
        ) else {
            return []
        }

        var items: [ScanGalleryItem] = []
        for url in urls where url.pathExtension.lowercased() == "zip" {
            // The files are checked before they are read, so a change made
            // during the read shows up as a difference on the next load.
            let files = ScanGalleryFiles(archiveURL: url)
            guard let archive = files.archive else { continue }
            if let known = previous[url], known.files == files {
                cache[url] = known
                items.append(known.item)
                continue
            }

            lastReadCount += 1
            let item = ScanGalleryItem(
                id: url,
                url: url,
                displayName: url.deletingPathExtension().lastPathComponent,
                createdAt: archive.createdAt,
                fileSizeBytes: archive.size,
                hasEditableFolder: files.hasEditableFolder,
                metadata: ScanGalleryMetadata.load(files: files)
            )
            // An unknown mode can come from a read that failed only this time,
            // so that scan is tried again on every load.
            if item.metadata.captureMode != nil {
                cache[url] = (files, item)
            }
            items.append(item)
        }
        return items.sorted { left, right in
            (left.createdAt ?? .distantPast) > (right.createdAt ?? .distantPast)
        }
    }
}

/// The state on disk of every file a gallery row is built from.
private struct ScanGalleryFiles: Equatable {
    let sessionURL: URL
    let archive: ScanGalleryFileState?
    let session: ScanGalleryFileState?
    let maskAuthoring: ScanGalleryFileState?
    let hasEditableFolder: Bool

    var hasSafeMaskAuthoringPlan: Bool {
        guard let maskAuthoring, maskAuthoring.isRegularFile else { return false }
        return (1...1_048_576).contains(maskAuthoring.size)
    }

    init(archiveURL: URL) {
        let folder = archiveURL.deletingPathExtension()
        let metadata = folder.appendingPathComponent("metadata", isDirectory: true)
        sessionURL = metadata.appendingPathComponent("session.json", isDirectory: false)
        archive = ScanGalleryFileState(path: archiveURL.path)
        session = ScanGalleryFileState(path: sessionURL.path)
        maskAuthoring = ScanGalleryFileState(
            path: metadata.appendingPathComponent("mask_authoring.json", isDirectory: false).path
        )
        hasEditableFolder = ScanGalleryFileState(path: folder.path)?.isDirectory == true
    }
}

/// One `lstat` result. Symbolic links are described, never followed.
private struct ScanGalleryFileState: Equatable {
    let size: Int64
    let createdAt: Date
    private let type: UInt32
    private let inode: UInt64
    private let modified: Int64
    private let changed: Int64

    var isRegularFile: Bool { type == UInt32(S_IFREG) }
    var isDirectory: Bool { type == UInt32(S_IFDIR) }

    init?(path: String) {
        var info = stat()
        guard lstat(path, &info) == 0 else { return nil }
        size = Int64(info.st_size)
        type = UInt32(info.st_mode) & UInt32(S_IFMT)
        inode = UInt64(info.st_ino)
        #if canImport(Darwin)
        createdAt = Date(timeIntervalSince1970: Self.seconds(info.st_birthtimespec))
        modified = Self.nanoseconds(info.st_mtimespec)
        changed = Self.nanoseconds(info.st_ctimespec)
        #else
        createdAt = Date(timeIntervalSince1970: Self.seconds(info.st_mtim))
        modified = Self.nanoseconds(info.st_mtim)
        changed = Self.nanoseconds(info.st_ctim)
        #endif
    }

    private static func seconds(_ time: timespec) -> TimeInterval {
        TimeInterval(time.tv_sec) + TimeInterval(time.tv_nsec) / 1_000_000_000
    }

    private static func nanoseconds(_ time: timespec) -> Int64 {
        Int64(time.tv_sec) &* 1_000_000_000 &+ Int64(time.tv_nsec)
    }
}
