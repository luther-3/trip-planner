import UIKit
import Capacitor
import CryptoKit

class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options connectionOptions: UIScene.ConnectionOptions) {
        guard let windowScene = scene as? UIWindowScene else { return }

        window = UIWindow(windowScene: windowScene)
        window?.rootViewController = TripPlannerBridgeViewController()
        window?.makeKeyAndVisible()

        SceneDelegateProxy.shared.scene(scene, willConnectTo: session, options: connectionOptions)
    }

    func scene(_ scene: UIScene, openURLContexts URLContexts: Set<UIOpenURLContext>) {
        SceneDelegateProxy.shared.scene(scene, openURLContexts: URLContexts)
    }

    func scene(_ scene: UIScene, continue userActivity: NSUserActivity) {
        SceneDelegateProxy.shared.scene(scene, continue: userActivity)
    }
}

final class TripPlannerBridgeViewController: CAPBridgeViewController {
    override func capacitorDidLoad() {
        bridge?.registerPluginInstance(TripBackupFilesPlugin())
    }
}

@objc(TripBackupFilesPlugin)
public final class TripBackupFilesPlugin: CAPPlugin, CAPBridgedPlugin, UIDocumentPickerDelegate {
    public let identifier = "TripBackupFilesPlugin"
    public let jsName = "TripBackupFiles"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "saveBackup", returnType: CAPPluginReturnPromise)
    ]

    private static let maxBackupBytes = 64 * 1024 * 1024
    private static let copyBufferBytes = 64 * 1024
    private static let exportDirectory = "trip-planner/mobile-backup-export/v1"

    private struct BackupRequest {
        let cacheFileName: String
        let expectedByteSize: Int
        let expectedSha256: String
    }

    private let stateLock = NSLock()
    private var pendingCall: CAPPluginCall?
    private var pendingRequest: BackupRequest?
    private var pendingPicker: UIDocumentPickerViewController?

    @objc func saveBackup(_ call: CAPPluginCall) {
        guard let cacheFileName = call.getString("cacheFileName"),
              Self.isValidCacheFileName(cacheFileName),
              let expectedByteSize = call.getInt("expectedByteSize"),
              expectedByteSize > 0,
              expectedByteSize <= Self.maxBackupBytes,
              let expectedSha256 = call.getString("expectedSha256"),
              Self.isValidSha256(expectedSha256) else {
            call.reject("备份导出参数无效。", "INVALID_ARGUMENT")
            return
        }

        let request = BackupRequest(
            cacheFileName: cacheFileName,
            expectedByteSize: expectedByteSize,
            expectedSha256: expectedSha256
        )
        guard beginExport(call, request: request) else {
            call.reject("已有备份导出正在进行。", "BUSY")
            return
        }

        call.keepAlive = true
        bridge?.saveCall(call)
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            do {
                let sourceURL = try self.resolveBackupSource(request.cacheFileName)
                try self.verifyBackup(
                    at: sourceURL,
                    expectedByteSize: request.expectedByteSize,
                    expectedSha256: request.expectedSha256
                )
                DispatchQueue.main.async {
                    self.presentSavePicker(for: call, sourceURL: sourceURL)
                }
            } catch {
                DispatchQueue.main.async {
                    self.finishPendingCall(error: ("备份文件无法通过完整性校验。", "SOURCE_INVALID"))
                }
            }
        }
    }

    private func presentSavePicker(for call: CAPPluginCall, sourceURL: URL) {
        guard isPending(call),
              let viewController = bridge?.viewController,
              viewController.presentedViewController == nil else {
            finishPendingCall(error: ("无法打开系统文件保存窗口。", "PICKER_UNAVAILABLE"))
            return
        }

        let picker = UIDocumentPickerViewController(forExporting: [sourceURL], asCopy: true)
        picker.delegate = self
        if let popover = picker.popoverPresentationController {
            popover.sourceView = viewController.view
            popover.sourceRect = CGRect(
                x: viewController.view.bounds.midX,
                y: viewController.view.bounds.midY,
                width: 0,
                height: 0
            )
            popover.permittedArrowDirections = []
        }
        pendingPicker = picker
        viewController.present(picker, animated: true)
    }

    public func documentPickerWasCancelled(_ controller: UIDocumentPickerViewController) {
        guard controller === pendingPicker else { return }
        finishPendingCall(result: ["cancelled": true])
    }

    public func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) {
        guard controller === pendingPicker,
              urls.count == 1,
              let request = pendingRequestSnapshot() else {
            finishPendingCall(error: ("无法确认备份文件已保存。", "EXPORT_FAILED"))
            return
        }

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            do {
                let sourceURL = try self.resolveBackupSource(request.cacheFileName)
                try self.verifyBackup(
                    at: sourceURL,
                    expectedByteSize: request.expectedByteSize,
                    expectedSha256: request.expectedSha256
                )
                DispatchQueue.main.async {
                    self.finishPendingCall(result: ["cancelled": false])
                }
            } catch {
                DispatchQueue.main.async {
                    self.finishPendingCall(error: ("备份文件无法通过完整性校验。", "SOURCE_INVALID"))
                }
            }
        }
    }

    private func finishPendingCall(result: [String: Any]? = nil, error: (String, String)? = nil) {
        stateLock.lock()
        guard let call = pendingCall else {
            stateLock.unlock()
            return
        }
        pendingCall = nil
        pendingRequest = nil
        pendingPicker = nil
        stateLock.unlock()

        call.keepAlive = false
        if let error {
            call.reject(error.0, error.1)
        } else {
            call.resolve(result ?? ["cancelled": false])
        }
        bridge?.releaseCall(call)
    }

    private func beginExport(_ call: CAPPluginCall, request: BackupRequest) -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        guard pendingCall == nil else { return false }
        pendingCall = call
        pendingRequest = request
        return true
    }

    private func isPending(_ call: CAPPluginCall) -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return pendingCall === call
    }

    private func pendingRequestSnapshot() -> BackupRequest? {
        stateLock.lock()
        defer { stateLock.unlock() }
        return pendingRequest
    }

    private func resolveBackupSource(_ cacheFileName: String) throws -> URL {
        guard Self.isValidCacheFileName(cacheFileName),
              let cacheURL = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first else {
            throw BackupExportError.invalidSource
        }

        let exportRoot = cacheURL
            .appendingPathComponent(Self.exportDirectory, isDirectory: true)
            .standardizedFileURL
            .resolvingSymlinksInPath()
        let canonicalCacheRoot = cacheURL.standardizedFileURL.resolvingSymlinksInPath()
        let source = exportRoot
            .appendingPathComponent(cacheFileName, isDirectory: false)
            .standardizedFileURL
            .resolvingSymlinksInPath()

        let cachePathPrefix = canonicalCacheRoot.path.hasSuffix("/")
            ? canonicalCacheRoot.path
            : canonicalCacheRoot.path + "/"
        guard exportRoot.path.hasPrefix(cachePathPrefix),
              source.deletingLastPathComponent() == exportRoot,
              source.lastPathComponent == cacheFileName else {
            throw BackupExportError.invalidSource
        }
        let attributes = try FileManager.default.attributesOfItem(atPath: source.path)
        guard attributes[.type] as? FileAttributeType == .typeRegular,
              let byteSize = attributes[.size] as? NSNumber,
              byteSize.intValue > 0,
              byteSize.intValue <= Self.maxBackupBytes else {
            throw BackupExportError.invalidSource
        }
        return source
    }

    private func verifyBackup(at url: URL, expectedByteSize: Int, expectedSha256: String) throws {
        guard Self.isValidSha256(expectedSha256),
              let byteSize = (try FileManager.default.attributesOfItem(atPath: url.path)[.size] as? NSNumber)?.intValue,
              byteSize == expectedByteSize,
              expectedByteSize > 0,
              expectedByteSize <= Self.maxBackupBytes else {
            throw BackupExportError.invalidSource
        }

        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        var byteCount = 0
        while let chunk = try handle.read(upToCount: Self.copyBufferBytes), !chunk.isEmpty {
            byteCount += chunk.count
            guard byteCount <= expectedByteSize, byteCount <= Self.maxBackupBytes else {
                throw BackupExportError.invalidSource
            }
            hasher.update(data: chunk)
        }

        let digest = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        guard byteCount == expectedByteSize, digest == expectedSha256 else {
            throw BackupExportError.invalidSource
        }
    }

    private static func isValidCacheFileName(_ value: String) -> Bool {
        value.range(
            of: #"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json$"#,
            options: .regularExpression
        ) != nil
    }

    private static func isValidSha256(_ value: String) -> Bool {
        value.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil
    }
}

private enum BackupExportError: Error {
    case invalidSource
}
