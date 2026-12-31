import Foundation
import zlib
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

enum ScanPackageWriterError: Error {
    case invalidScanId
    case scanDirectoryAlreadyExists(URL)
    case missingScanDirectory(URL)
    case unsupportedLargeFile(URL)
    case unsupportedLargeArchive
    case invalidCaptureMaskImagePath
    case invalidCaptureMaskPNG
    case captureMaskAlreadyExists(URL)
    case unsafeMaskAuthoringPath
}

/// Creates and exports the on-device scan package.
///
/// This file will create the scan folder structure, place images/depth/ARKit data
/// in their directories, and zip the completed package for sharing or upload.
final class ScanPackageWriter {
    let rootDirectory: URL

    private let fileManager: FileManager
    private let metadataWriter: MetadataWriter
    private let publishArchive: (URL, URL) throws -> Void
    private let cloneArchive: (URL, URL) throws -> Void
    private let checkArchive: (URL) throws -> Void

    init(
        rootDirectory: URL = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Scans", isDirectory: true),
        fileManager: FileManager = .default,
        metadataWriter: MetadataWriter = MetadataWriter(),
        cloneArchive: @escaping (URL, URL) throws -> Void = ScanPackageWriter.cloneArchiveCopyOnWrite,
        checkArchive: @escaping (URL) throws -> Void = ScanPackageWriter.checkFinishedArchive,
        publishArchive: @escaping (URL, URL) throws -> Void = ScanPackageWriter.publishArchiveAtomically
    ) {
        self.rootDirectory = rootDirectory
        self.fileManager = fileManager
        self.metadataWriter = metadataWriter
        self.publishArchive = publishArchive
        self.cloneArchive = cloneArchive
        self.checkArchive = checkArchive
    }

    @discardableResult
    func createNewScanFolder(scanId: String) throws -> URL {
        guard isSafeScanId(scanId) else {
            throw ScanPackageWriterError.invalidScanId
        }

        let scanDirectory = rootDirectory.appendingPathComponent(scanId, isDirectory: true)
        let subdirectories = ["images", "depth", "arkit", "metadata", "preview", "video"]

        try fileManager.createDirectory(
            at: rootDirectory,
            withIntermediateDirectories: true
        )
        // mkdir claims this capture exclusively; FileManager accepts an existing directory.
        guard scanDirectory.path.withCString({ mkdir($0, 0o700) }) == 0 else {
            if errno == EEXIST {
                throw ScanPackageWriterError.scanDirectoryAlreadyExists(scanDirectory)
            }
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }

        for subdirectory in subdirectories {
            try fileManager.createDirectory(
                at: scanDirectory.appendingPathComponent(subdirectory, isDirectory: true),
                withIntermediateDirectories: true
            )
        }

        return scanDirectory
    }

    @discardableResult
    func saveFrameMetadata(_ frames: [CapturedFrameMetadata], in scanDirectory: URL) throws -> URL {
        try metadataWriter.writeFrameMetadata(
            frames,
            to: scanDirectory.appendingPathComponent("metadata", isDirectory: true)
        )
    }

    @discardableResult
    func saveSessionMetadata(_ session: ScanSessionMetadata, in scanDirectory: URL) throws -> URL {
        try metadataWriter.writeSessionMetadata(
            session,
            to: scanDirectory.appendingPathComponent("metadata", isDirectory: true)
        )
    }

    @discardableResult
    func saveMotionMetadata(_ samples: [MotionSampleMetadata], in scanDirectory: URL) throws -> URL {
        try metadataWriter.writeMotionMetadata(
            samples,
            to: scanDirectory.appendingPathComponent("metadata", isDirectory: true)
        )
    }

    @discardableResult
    func saveVideoMetadata(_ videos: [VideoCaptureMetadata], in scanDirectory: URL) throws -> URL {
        try metadataWriter.writeVideoMetadata(
            videos,
            to: scanDirectory.appendingPathComponent("metadata", isDirectory: true)
        )
    }

    @discardableResult
    func saveManifest(_ manifest: ScanPackageManifest, in scanDirectory: URL) throws -> URL {
        try metadataWriter.writeManifest(
            manifest,
            to: scanDirectory.appendingPathComponent("metadata", isDirectory: true)
        )
    }

    @discardableResult
    func saveMaskAuthoringPlan<Plan: Encodable>(
        _ plan: Plan,
        in scanDirectory: URL
    ) throws -> URL {
        let metadataDirectory = scanDirectory.appendingPathComponent("metadata", isDirectory: true)
        try fileManager.createDirectory(at: metadataDirectory, withIntermediateDirectories: true)
        let destination = metadataDirectory.appendingPathComponent("mask_authoring.json")
        if fileManager.fileExists(atPath: destination.path) {
            let values = try destination.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
            guard values.isRegularFile == true, values.isSymbolicLink != true else {
                throw ScanPackageWriterError.unsafeMaskAuthoringPath
            }
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let data = try encoder.encode(plan)
        try data.write(to: destination, options: .atomic)
        return destination
    }

    @discardableResult
    func saveCaptureMask(
        _ pngData: Data,
        forImagePath imagePath: String,
        in scanDirectory: URL
    ) throws -> URL {
        let components = imagePath.split(separator: "/", omittingEmptySubsequences: false)
        guard components.count == 2,
              components[0] == "images",
              !components[1].isEmpty,
              components[1] != ".",
              components[1] != "..",
              !imagePath.contains("\\") else {
            throw ScanPackageWriterError.invalidCaptureMaskImagePath
        }
        let pngSignature = Data([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])
        guard pngData.count >= pngSignature.count,
              pngData.prefix(pngSignature.count) == pngSignature else {
            throw ScanPackageWriterError.invalidCaptureMaskPNG
        }
        let captureDirectory = scanDirectory
            .appendingPathComponent("masks", isDirectory: true)
            .appendingPathComponent("capture", isDirectory: true)
        try fileManager.createDirectory(at: captureDirectory, withIntermediateDirectories: true)
        let destination = captureDirectory.appendingPathComponent(String(components[1]) + ".png")
        guard !fileManager.fileExists(atPath: destination.path) else {
            throw ScanPackageWriterError.captureMaskAlreadyExists(destination)
        }
        try pngData.write(to: destination, options: .withoutOverwriting)
        return destination
    }

    @discardableResult
    func zipScanFolder(at scanDirectory: URL) throws -> URL {
        var isDirectory: ObjCBool = false
        guard fileManager.fileExists(atPath: scanDirectory.path, isDirectory: &isDirectory),
              isDirectory.boolValue else {
            throw ScanPackageWriterError.missingScanDirectory(scanDirectory)
        }

        return try publishNewArchive(for: scanDirectory) { temporaryURL, _ in
            let archiveWriter = ZipArchiveWriter(fileManager: fileManager)
            do {
                try archiveWriter.writeArchive(
                    sourceDirectory: scanDirectory,
                    destinationURL: temporaryURL
                )
                try checkArchive(temporaryURL)
            } catch where !wouldFailAgain(error) {
                try? fileManager.removeItem(at: temporaryURL)
                recordZipFallback(after: error, in: scanDirectory)
                try archiveWriter.writeArchive(
                    sourceDirectory: scanDirectory,
                    destinationURL: temporaryURL,
                    checksumFirst: true
                )
            }
        }
    }

    /// Limits, a full disk and a missing file stop either way of writing the ZIP.
    private func wouldFailAgain(_ error: Error) -> Bool {
        if error is ScanPackageWriterError { return true }
        let error = error as NSError
        if error.domain == NSCocoaErrorDomain,
           [CocoaError.fileWriteOutOfSpace, .fileReadNoSuchFile, .fileNoSuchFile]
               .contains(CocoaError.Code(rawValue: error.code)) {
            return true
        }
        let cause = (error.userInfo[NSUnderlyingErrorKey] as? Error).map { $0 as NSError } ?? error
        return cause.domain == NSPOSIXErrorDomain
            && [ENOSPC, EDQUOT, ENOENT].contains(Int32(cause.code))
    }

    /// Travels inside the ZIP, so the scan itself says how it was written.
    private func recordZipFallback(after error: Error, in scanDirectory: URL) {
        let reason = error as NSError
        let record = ["zip_writer": "checksum_first", "reason": "\(reason.domain) \(reason.code)"]
        guard let data = try? JSONEncoder().encode(record) else { return }
        try? data.write(
            to: scanDirectory.appendingPathComponent("metadata/zip_fallback.json"),
            options: .atomic
        )
    }

    /// Brings the scan ZIP up to date after `changedFile` alone was added or rewritten.
    ///
    /// Works on a copy-on-write clone, so the photos and video are not copied again. If
    /// the clone is not possible, the ZIP is not exactly what this app would have written
    /// for the rest of the folder, or anything inside it is damaged, the whole ZIP is
    /// written again from the folder.
    @discardableResult
    func updateScanZip(at scanDirectory: URL, changedFile: URL) throws -> URL {
        do {
            return try publishNewArchive(for: scanDirectory) { temporaryURL, destinationURL in
                let values = try destinationURL.resourceValues(
                    forKeys: [.isRegularFileKey, .contentModificationDateKey]
                )
                guard values.isRegularFile == true,
                      let archiveDate = values.contentModificationDate else {
                    throw ZipArchiveWriter.ArchiveError.unexpectedArchive
                }
                try cloneArchive(destinationURL, temporaryURL)
                try ZipArchiveWriter(fileManager: fileManager).updateArchive(
                    at: temporaryURL,
                    writtenAt: archiveDate,
                    sourceDirectory: scanDirectory,
                    changedFile: changedFile
                )
                try checkArchive(temporaryURL)
            }
        } catch {
            return try zipScanFolder(at: scanDirectory)
        }
    }

    private func publishNewArchive(
        for scanDirectory: URL,
        write: (_ temporaryURL: URL, _ destinationURL: URL) throws -> Void
    ) throws -> URL {
        let destinationURL = scanDirectory
            .deletingPathExtension()
            .appendingPathExtension("zip")
        let temporaryURL = destinationURL
            .deletingLastPathComponent()
            .appendingPathComponent(".\(destinationURL.lastPathComponent).\(UUID().uuidString).tmp")

        do {
            try write(temporaryURL, destinationURL)
            try publishArchive(temporaryURL, destinationURL)
        } catch {
            if fileManager.fileExists(atPath: temporaryURL.path) {
                try? fileManager.removeItem(at: temporaryURL)
            }

            throw error
        }

        return destinationURL
    }

    static func checkFinishedArchive(_ archiveURL: URL) throws {
        try ZipArchiveWriter(fileManager: .default).checkArchive(at: archiveURL)
    }

    private static func cloneArchiveCopyOnWrite(_ sourceURL: URL, _ cloneURL: URL) throws {
        #if canImport(Darwin)
        let result = sourceURL.path.withCString { source in
            cloneURL.path.withCString { clone in
                clonefile(source, clone, 0)
            }
        }
        guard result == 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        #else
        throw NSError(domain: NSPOSIXErrorDomain, code: Int(ENOTSUP))
        #endif
    }

    private static func publishArchiveAtomically(_ temporaryURL: URL, _ destinationURL: URL) throws {
        // Both paths are siblings, so rename publishes on the same filesystem. A failed
        // rename leaves the previous ZIP untouched; there is no remove-then-move gap.
        let result = temporaryURL.path.withCString { source in
            destinationURL.path.withCString { destination in
                rename(source, destination)
            }
        }
        guard result == 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
    }

    private func isSafeScanId(_ scanId: String) -> Bool {
        guard !scanId.isEmpty else { return false }

        let allowedCharacters = CharacterSet.alphanumerics
            .union(CharacterSet(charactersIn: "_-"))

        return scanId.unicodeScalars.allSatisfy { allowedCharacters.contains($0) }
    }
}

private struct ZipArchiveWriter {
    enum ArchiveError: Error {
        case unexpectedArchive
    }

    private struct Entry {
        let path: String
        let crc32: UInt32
        let compressedSize: UInt32
        let uncompressedSize: UInt32
        let localHeaderOffset: UInt32
        let isDirectory: Bool
    }

    private let fileManager: FileManager

    init(fileManager: FileManager) {
        self.fileManager = fileManager
    }

    /// `checksumFirst` reads every file twice, with code independent of the faster way: the
    /// writer used when a ZIP made the faster way fails.
    func writeArchive(
        sourceDirectory: URL,
        destinationURL: URL,
        checksumFirst: Bool = false
    ) throws {
        let entries = try archiveURLs(for: sourceDirectory)
        var centralDirectoryEntries: [Entry] = []
        var archiveOffset: UInt32 = 0

        _ = fileManager.createFile(atPath: destinationURL.path, contents: nil)
        let archive = try FileHandle(forWritingTo: destinationURL)
        defer {
            try? archive.close()
        }

        let buffer = UnsafeMutableRawBufferPointer.allocate(byteCount: 1024 * 1024, alignment: 16)
        defer { buffer.deallocate() }

        for url in entries {
            let isDirectory = try resourceIsDirectory(url)
            let path = relativeArchivePath(
                for: url,
                isDirectory: isDirectory,
                sourceDirectory: sourceDirectory
            )
            centralDirectoryEntries.append(
                try checksumFirst
                    ? writeEntryChecksumFirst(
                        url,
                        path: path,
                        isDirectory: isDirectory,
                        to: archive,
                        offset: &archiveOffset
                    )
                    : writeEntry(
                        url,
                        path: path,
                        isDirectory: isDirectory,
                        to: archive,
                        offset: &archiveOffset,
                        buffer: buffer
                    )
            )
        }

        try writeCentralDirectory(centralDirectoryEntries, to: archive, offset: &archiveOffset)
    }

    /// Replaces or adds `changedFile` in an archive this writer made earlier. Throws, for
    /// the caller to write a full archive, unless every other entry still matches the folder.
    func updateArchive(
        at archiveURL: URL,
        writtenAt archiveDate: Date,
        sourceDirectory: URL,
        changedFile: URL
    ) throws {
        let archive = try FileHandle(forUpdating: archiveURL)
        defer {
            try? archive.close()
        }

        var (entries, archiveOffset) = try readEntries(from: archive)
        let changedPath = relativeArchivePath(
            for: changedFile,
            isDirectory: false,
            sourceDirectory: sourceDirectory
        )
        if let index = entries.firstIndex(where: { $0.path == changedPath }) {
            let replaced = entries.remove(at: index)
            // An earlier update left this entry last: write over it, so repeated
            // updates do not grow the archive.
            if index == entries.count {
                archiveOffset = replaced.localHeaderOffset
            }
        }

        var unmatched = Dictionary(entries.map { ($0.path, $0) }, uniquingKeysWith: { first, _ in first })
        guard unmatched.count == entries.count else { throw ArchiveError.unexpectedArchive }
        for url in try archiveURLs(for: sourceDirectory) {
            let values = try url.resourceValues(
                forKeys: [.isDirectoryKey, .fileSizeKey, .contentModificationDateKey]
            )
            let path = relativeArchivePath(
                for: url,
                isDirectory: values.isDirectory == true,
                sourceDirectory: sourceDirectory
            )
            if path == changedPath { continue }
            guard let entry = unmatched.removeValue(forKey: path),
                  entry.isDirectory == (values.isDirectory == true) else {
                throw ArchiveError.unexpectedArchive
            }
            if entry.isDirectory { continue }
            guard values.fileSize == Int(entry.uncompressedSize),
                  let modified = values.contentModificationDate,
                  modified <= archiveDate else {
                throw ArchiveError.unexpectedArchive
            }
        }
        guard unmatched.isEmpty else { throw ArchiveError.unexpectedArchive }

        try archive.truncate(atOffset: UInt64(archiveOffset))
        try archive.seek(toOffset: UInt64(archiveOffset))
        let buffer = UnsafeMutableRawBufferPointer.allocate(byteCount: 64 * 1024, alignment: 16)
        defer { buffer.deallocate() }
        entries.append(
            try writeEntry(
                changedFile,
                path: changedPath,
                isDirectory: false,
                to: archive,
                offset: &archiveOffset,
                buffer: buffer
            )
        )
        try writeCentralDirectory(entries, to: archive, offset: &archiveOffset)
        // Reach storage before the rename replaces a good ZIP. Only the new bytes are dirty.
        try archive.synchronize()
    }

    /// Reads a finished archive back. Throws unless every header is as this writer makes
    /// them and every file still matches its checksum.
    func checkArchive(at archiveURL: URL) throws {
        let archive = try FileHandle(forReadingFrom: archiveURL)
        defer {
            try? archive.close()
        }
        let buffer = UnsafeMutableRawBufferPointer.allocate(byteCount: 1024 * 1024, alignment: 16)
        defer { buffer.deallocate() }

        for entry in try readEntries(from: archive).0 {
            let headerSize = 30 + entry.path.utf8.count
            try archive.seek(toOffset: UInt64(entry.localHeaderOffset) + UInt64(headerSize))
            var crc = crc32(0, nil, 0)
            var size = 0
            try readChunks(from: archive, limit: Int(entry.uncompressedSize), buffer: buffer) { chunk in
                crc = crc32(crc, chunk.bindMemory(to: UInt8.self).baseAddress, uInt(chunk.count))
                size += chunk.count
            }
            guard size == Int(entry.uncompressedSize), UInt32(crc) == entry.crc32 else {
                throw ArchiveError.unexpectedArchive
            }
        }
    }

    /// Reads back the entries and central directory offset, accepting only the exact
    /// headers this writer produces, in order and within the file.
    private func readEntries(from archive: FileHandle) throws -> ([Entry], UInt32) {
        func read(_ count: Int, at offset: UInt64) throws -> Data {
            try archive.seek(toOffset: offset)
            guard let data = try archive.read(upToCount: count), data.count == count else {
                throw ArchiveError.unexpectedArchive
            }
            return data
        }

        let endRecordSize: UInt64 = 22
        let archiveSize = try archive.seekToEnd()
        guard archiveSize > endRecordSize, archiveSize <= UInt64(UInt32.max) else {
            throw ArchiveError.unexpectedArchive
        }
        let endRecord = try read(Int(endRecordSize), at: archiveSize - endRecordSize)
        let directorySize = endRecord.littleEndianUInt32(at: 12)
        let directoryOffset = endRecord.littleEndianUInt32(at: 16)
        guard directorySize > 0,
              directorySize <= 16 * 1024 * 1024,
              UInt64(directoryOffset) + UInt64(directorySize) + endRecordSize == archiveSize else {
            throw ArchiveError.unexpectedArchive
        }

        let directory = try read(Int(directorySize), at: UInt64(directoryOffset))
        var entries: [Entry] = []
        var position = 0
        var previousEnd: UInt64 = 0
        while position < directory.count {
            guard directory.count - position >= 46 else { throw ArchiveError.unexpectedArchive }
            let pathLength = Int(directory.littleEndianUInt32(at: position + 28) & 0xffff)
            let headerEnd = position + 46 + pathLength
            guard headerEnd <= directory.count,
                  let path = String(data: directory[(position + 46)..<headerEnd], encoding: .utf8) else {
                throw ArchiveError.unexpectedArchive
            }
            let entry = Entry(
                path: path,
                crc32: directory.littleEndianUInt32(at: position + 16),
                compressedSize: directory.littleEndianUInt32(at: position + 20),
                uncompressedSize: directory.littleEndianUInt32(at: position + 24),
                localHeaderOffset: directory.littleEndianUInt32(at: position + 42),
                isDirectory: path.hasSuffix("/")
            )
            let localHeader = localFileHeader(
                encodedPath: try encodedArchivePath(path),
                crc: entry.crc32,
                fileSize: entry.uncompressedSize
            )
            let localOffset = UInt64(entry.localHeaderOffset)
            let entryEnd = localOffset + UInt64(localHeader.count) + UInt64(entry.uncompressedSize)
            guard entry.compressedSize == entry.uncompressedSize,
                  localOffset >= previousEnd,
                  entryEnd <= UInt64(directoryOffset),
                  try centralDirectoryHeader(for: entry) == directory[position..<headerEnd],
                  try read(localHeader.count, at: localOffset) == localHeader else {
                throw ArchiveError.unexpectedArchive
            }
            entries.append(entry)
            previousEnd = entryEnd
            position = headerEnd
        }

        let expectedEndRecord = try endOfCentralDirectoryRecord(
            entryCount: entries.count,
            centralDirectorySize: directorySize,
            centralDirectoryOffset: directoryOffset
        )
        guard endRecord == expectedEndRecord else { throw ArchiveError.unexpectedArchive }
        return (entries, directoryOffset)
    }

    /// Streams one file into the archive, checksumming the same bytes it writes. The
    /// checksum and size are only known afterwards, so they are then filled into the header.
    private func writeEntry(
        _ url: URL,
        path: String,
        isDirectory: Bool,
        to archive: FileHandle,
        offset: inout UInt32,
        buffer: UnsafeMutableRawBufferPointer
    ) throws -> Entry {
        let expectedSize = isDirectory ? 0 : try uint32FileSize(url)
        let localHeaderOffset = offset
        let header = localFileHeader(
            encodedPath: try encodedArchivePath(path),
            crc: 0,
            fileSize: expectedSize
        )
        try write(header, to: archive, offset: &offset)

        var crc: UInt32 = 0
        var fileSize: UInt32 = 0
        if !isDirectory {
            let dataOffset = offset
            crc = try writeFileData(url, to: archive, offset: &offset, buffer: buffer)
            fileSize = offset - dataOffset

            var checksumAndSizes = Data()
            checksumAndSizes.appendUInt32(crc)
            checksumAndSizes.appendUInt32(fileSize)
            checksumAndSizes.appendUInt32(fileSize)
            try archive.seek(toOffset: UInt64(localHeaderOffset) + 14)
            try archive.write(contentsOf: checksumAndSizes)
            try archive.seek(toOffset: UInt64(offset))
        }

        return Entry(
            path: path,
            crc32: crc,
            compressedSize: fileSize,
            uncompressedSize: fileSize,
            localHeaderOffset: localHeaderOffset,
            isDirectory: isDirectory
        )
    }

    private func writeEntryChecksumFirst(
        _ url: URL,
        path: String,
        isDirectory: Bool,
        to archive: FileHandle,
        offset: inout UInt32
    ) throws -> Entry {
        let localHeaderOffset = offset
        let fileSize = isDirectory ? 0 : try uint32FileSize(url)
        let crc = isDirectory ? 0 : try CRC32.checksum(fileAt: url)
        let header = localFileHeader(
            encodedPath: try encodedArchivePath(path),
            crc: crc,
            fileSize: fileSize
        )
        try write(header, to: archive, offset: &offset)

        if !isDirectory {
            let source = try FileHandle(forReadingFrom: url)
            defer {
                try? source.close()
            }
            while let data = try source.read(upToCount: 1024 * 1024), !data.isEmpty {
                try write(data, to: archive, offset: &offset)
            }
        }

        return Entry(
            path: path,
            crc32: crc,
            compressedSize: fileSize,
            uncompressedSize: fileSize,
            localHeaderOffset: localHeaderOffset,
            isDirectory: isDirectory
        )
    }

    private func writeCentralDirectory(
        _ entries: [Entry],
        to archive: FileHandle,
        offset: inout UInt32
    ) throws {
        let centralDirectoryOffset = offset

        for entry in entries {
            try write(
                try centralDirectoryHeader(for: entry),
                to: archive,
                offset: &offset
            )
        }

        let endRecord = try endOfCentralDirectoryRecord(
            entryCount: entries.count,
            centralDirectorySize: offset - centralDirectoryOffset,
            centralDirectoryOffset: centralDirectoryOffset
        )
        try write(endRecord, to: archive, offset: &offset)
    }

    private func localFileHeader(encodedPath: Data, crc: UInt32, fileSize: UInt32) -> Data {
        var header = Data()
        header.appendUInt32(0x04034b50)
        header.appendUInt16(20)
        header.appendUInt16(0x0800)
        header.appendUInt16(0)
        header.appendUInt16(0)
        header.appendUInt16(33)
        header.appendUInt32(crc)
        header.appendUInt32(fileSize)
        header.appendUInt32(fileSize)
        header.appendUInt16(UInt16(encodedPath.count))
        header.appendUInt16(0)
        header.append(encodedPath)
        return header
    }

    private func centralDirectoryHeader(for entry: Entry) throws -> Data {
        let encodedPath = try encodedArchivePath(entry.path)
        let externalAttributes: UInt32 = entry.isDirectory ? 0x10 : 0
        var header = Data()

        header.appendUInt32(0x02014b50)
        header.appendUInt16(20)
        header.appendUInt16(20)
        header.appendUInt16(0x0800)
        header.appendUInt16(0)
        header.appendUInt16(0)
        header.appendUInt16(33)
        header.appendUInt32(entry.crc32)
        header.appendUInt32(entry.compressedSize)
        header.appendUInt32(entry.uncompressedSize)
        header.appendUInt16(UInt16(encodedPath.count))
        header.appendUInt16(0)
        header.appendUInt16(0)
        header.appendUInt16(0)
        header.appendUInt16(0)
        header.appendUInt32(externalAttributes)
        header.appendUInt32(entry.localHeaderOffset)
        header.append(encodedPath)
        return header
    }

    private func encodedArchivePath(_ path: String) throws -> Data {
        let encodedPath = Data(path.utf8)
        guard encodedPath.count <= UInt16.max else {
            throw ScanPackageWriterError.unsupportedLargeArchive
        }

        return encodedPath
    }

    private func endOfCentralDirectoryRecord(
        entryCount: Int,
        centralDirectorySize: UInt32,
        centralDirectoryOffset: UInt32
    ) throws -> Data {
        guard entryCount <= UInt16.max else {
            throw ScanPackageWriterError.unsupportedLargeArchive
        }

        let entryCount = UInt16(entryCount)
        var record = Data()
        record.appendUInt32(0x06054b50)
        record.appendUInt16(0)
        record.appendUInt16(0)
        record.appendUInt16(entryCount)
        record.appendUInt16(entryCount)
        record.appendUInt32(centralDirectorySize)
        record.appendUInt32(centralDirectoryOffset)
        record.appendUInt16(0)
        return record
    }

    private func write(_ data: Data, to archive: FileHandle, offset: inout UInt32) throws {
        try advanceOffset(by: UInt64(data.count), offset: &offset)
        try archive.write(contentsOf: data)
    }

    private func writeFileData(
        _ url: URL,
        to archive: FileHandle,
        offset: inout UInt32,
        buffer: UnsafeMutableRawBufferPointer
    ) throws -> UInt32 {
        let source = try FileHandle(forReadingFrom: url)
        defer {
            try? source.close()
        }

        var crc = crc32(0, nil, 0)
        try readChunks(from: source, buffer: buffer) { chunk in
            crc = crc32(crc, chunk.bindMemory(to: UInt8.self).baseAddress, uInt(chunk.count))
            guard let bytes = chunk.baseAddress else { return }
            try write(
                Data(
                    bytesNoCopy: UnsafeMutableRawPointer(mutating: bytes),
                    count: chunk.count,
                    deallocator: .none
                ),
                to: archive,
                offset: &offset
            )
        }

        return UInt32(crc)
    }

    /// Reads to the end of the file, or `limit` bytes. One reused buffer keeps memory flat;
    /// FileHandle.read would return a new autoreleased block for every megabyte.
    private func readChunks(
        from file: FileHandle,
        limit: Int = .max,
        buffer: UnsafeMutableRawBufferPointer,
        _ body: (UnsafeRawBufferPointer) throws -> Void
    ) throws {
        var remaining = limit
        while remaining > 0 {
            let count = read(file.fileDescriptor, buffer.baseAddress, min(buffer.count, remaining))
            if count < 0 {
                if errno == EINTR { continue }
                throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
            }
            if count == 0 {
                break
            }

            remaining -= count
            try body(UnsafeRawBufferPointer(rebasing: buffer[..<count]))
        }
    }

    private func uint32FileSize(_ url: URL) throws -> UInt32 {
        let values = try url.resourceValues(forKeys: [.fileSizeKey])
        guard let fileSize = values.fileSize,
              fileSize >= 0,
              fileSize <= UInt32.max else {
            throw ScanPackageWriterError.unsupportedLargeFile(url)
        }

        return UInt32(fileSize)
    }

    private func advanceOffset(by byteCount: UInt64, offset: inout UInt32) throws {
        guard UInt64(offset) + byteCount <= UInt64(UInt32.max) else {
            throw ScanPackageWriterError.unsupportedLargeArchive
        }

        offset += UInt32(byteCount)
    }

    private func archiveURLs(for sourceDirectory: URL) throws -> [URL] {
        let keys: [URLResourceKey] = [.isDirectoryKey]
        guard let enumerator = fileManager.enumerator(
            at: sourceDirectory,
            includingPropertiesForKeys: keys,
            options: [.skipsHiddenFiles]
        ) else {
            return [sourceDirectory]
        }

        var urls = [sourceDirectory]
        for case let url as URL in enumerator {
            urls.append(url)
        }

        return urls.sorted { $0.path < $1.path }
    }

    private func relativeArchivePath(
        for url: URL,
        isDirectory: Bool,
        sourceDirectory: URL
    ) -> String {
        let parentDirectory = sourceDirectory.deletingLastPathComponent()
        let parentPath = parentDirectory.standardizedFileURL.path
        let targetPath = url.standardizedFileURL.path

        var relative = String(targetPath.dropFirst(parentPath.count))
        if relative.hasPrefix("/") {
            relative.removeFirst()
        }

        if isDirectory, !relative.hasSuffix("/") {
            relative.append("/")
        }

        return relative
    }

    private func resourceIsDirectory(_ url: URL) throws -> Bool {
        let values = try url.resourceValues(forKeys: [.isDirectoryKey])
        return values.isDirectory == true
    }
}

private enum CRC32 {
    private static let table: [UInt32] = (0..<256).map { index in
        var value = UInt32(index)
        for _ in 0..<8 {
            if value & 1 == 1 {
                value = 0xedb88320 ^ (value >> 1)
            } else {
                value >>= 1
            }
        }
        return value
    }

    static func checksum(fileAt url: URL) throws -> UInt32 {
        let file = try FileHandle(forReadingFrom: url)
        defer {
            try? file.close()
        }

        var crc: UInt32 = 0xffffffff
        while let data = try file.read(upToCount: 1024 * 1024), !data.isEmpty {
            for byte in data {
                crc = table[Int((crc ^ UInt32(byte)) & 0xff)] ^ (crc >> 8)
            }
        }

        return crc ^ 0xffffffff
    }
}

private extension Data {
    func littleEndianUInt32(at offset: Int) -> UInt32 {
        (0..<4).reduce(0) { value, index in
            value | UInt32(self[startIndex + offset + index]) << UInt32(8 * index)
        }
    }

    mutating func appendUInt16(_ value: UInt16) {
        append(contentsOf: [
            UInt8(value & 0x00ff),
            UInt8((value & 0xff00) >> 8)
        ])
    }

    mutating func appendUInt32(_ value: UInt32) {
        append(contentsOf: [
            UInt8(value & 0x000000ff),
            UInt8((value & 0x0000ff00) >> 8),
            UInt8((value & 0x00ff0000) >> 16),
            UInt8((value & 0xff000000) >> 24)
        ])
    }
}
