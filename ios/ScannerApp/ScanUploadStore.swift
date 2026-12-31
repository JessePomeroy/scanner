import Combine
import Foundation

struct ScanUploadNotice: Identifiable {
    enum Kind: Equatable {
        case success
        case failure
    }

    let id = UUID()
    let kind: Kind
    let title: String
    let message: String
}

/// Keeps the phone from locking itself until the last piece of work that needs it has ended.
@MainActor
final class AutoLockPause {
    private let setPaused: @MainActor (Bool) -> Void
    private var workCount = 0

    init(setPaused: @escaping @MainActor (Bool) -> Void) {
        self.setPaused = setPaused
    }

    func begin() {
        workCount += 1
        if workCount == 1 { setPaused(true) }
    }

    func end() {
        workCount -= 1
        if workCount == 0 { setPaused(false) }
    }
}

@MainActor
final class ScanUploadStore: ObservableObject {
    @Published private(set) var uploadingArchiveURL: URL?
    @Published private(set) var notice: ScanUploadNotice?

    private let client: ScanUploading
    private let autoLockPause: AutoLockPause?

    init(client: ScanUploading, autoLockPause: AutoLockPause? = nil) {
        self.client = client
        self.autoLockPause = autoLockPause
    }

    var isUploading: Bool {
        uploadingArchiveURL != nil
    }

    func isUploading(_ archiveURL: URL) -> Bool {
        uploadingArchiveURL == archiveURL
    }

    func upload(
        archiveURL: URL,
        baseURLString: String,
        maskProfile: ReconstructionMaskProfile = .sceneGeometry
    ) async {
        guard uploadingArchiveURL == nil else { return }

        let trimmedBaseURL = baseURLString.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let baseURL = URL(string: trimmedBaseURL), !trimmedBaseURL.isEmpty else {
            notice = ScanUploadNotice(
                kind: .failure,
                title: "Unable to Upload Scan",
                message: ReconstructionJobClientError.invalidBaseURL.localizedDescription
            )
            return
        }

        uploadingArchiveURL = archiveURL
        notice = nil
        autoLockPause?.begin()
        defer {
            uploadingArchiveURL = nil
            autoLockPause?.end()
        }

        do {
            let job = try await client.uploadScan(
                archiveURL: archiveURL,
                baseURL: baseURL,
                maskProfile: maskProfile
            )
            notice = Self.notice(for: job, archiveURL: archiveURL)
        } catch is CancellationError {
            notice = ScanUploadNotice(
                kind: .failure,
                title: "Upload Cancelled",
                message: "The scan ZIP remains available in the gallery."
            )
        } catch {
            notice = ScanUploadNotice(
                kind: .failure,
                title: "Unable to Upload Scan",
                message: error.localizedDescription
            )
        }
    }

    func clearNotice() {
        notice = nil
    }

    private static func notice(for job: ReconstructionJob, archiveURL: URL) -> ScanUploadNotice {
        let scanName = archiveURL.deletingPathExtension().lastPathComponent
        let detail = job.message.flatMap { $0.isEmpty ? nil : $0 } ?? job.status.title

        if job.status == .failed {
            return ScanUploadNotice(
                kind: .failure,
                title: "Backend Rejected Scan",
                message: "\(scanName): \(detail)"
            )
        }
        return ScanUploadNotice(
            kind: .success,
            title: "Scan Uploaded",
            message: "\(scanName): \(detail) Check the Jobs tab for status."
        )
    }
}
