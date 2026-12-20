import { Capacitor, registerPlugin } from '@capacitor/core'

export interface ExportNativeBackupFileOptions {
  cacheFileName: string
  expectedByteSize: number
  expectedSha256: string
}

export interface ExportNativeBackupFileResult {
  cancelled: boolean
}

interface TripBackupFilesPlugin {
  saveBackup(options: ExportNativeBackupFileOptions): Promise<ExportNativeBackupFileResult>
}

const nativeBackupLimitBytes = 64 * 1024 * 1024
const cacheFileNamePattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json$/
const sha256Pattern = /^[0-9a-f]{64}$/
const tripBackupFiles = registerPlugin<TripBackupFilesPlugin>('TripBackupFiles')

/** Opens the native save-as picker for a validated JSON file already in the fixed app cache. */
export async function exportNativeBackupFile(
  options: ExportNativeBackupFileOptions
): Promise<ExportNativeBackupFileResult> {
  if (!Capacitor.isNativePlatform()) {
    throw new Error('Native backup export is unavailable in this browser.')
  }

  if (
    !cacheFileNamePattern.test(options.cacheFileName) ||
    !Number.isSafeInteger(options.expectedByteSize) ||
    options.expectedByteSize <= 0 ||
    options.expectedByteSize > nativeBackupLimitBytes ||
    !sha256Pattern.test(options.expectedSha256)
  ) {
    throw new TypeError('Backup export metadata is invalid.')
  }

  const result = await tripBackupFiles.saveBackup({
    cacheFileName: options.cacheFileName,
    expectedByteSize: options.expectedByteSize,
    expectedSha256: options.expectedSha256
  })
  if (typeof result?.cancelled !== 'boolean') {
    throw new Error('Native backup export returned an invalid result.')
  }
  return { cancelled: result.cancelled }
}
