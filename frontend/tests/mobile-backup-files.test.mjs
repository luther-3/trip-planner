import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

const frontendFiles = {
  adapter: new URL('../src/mobile/backup-files.ts', import.meta.url),
  androidActivity: new URL('../android/app/src/main/java/com/tripplanner/companion/MainActivity.java', import.meta.url),
  androidPlugin: new URL('../android/app/src/main/java/com/tripplanner/companion/TripBackupFilesPlugin.java', import.meta.url),
  androidManifest: new URL('../android/app/src/main/AndroidManifest.xml', import.meta.url),
  iosScene: new URL('../ios/App/App/SceneDelegate.swift', import.meta.url)
}

test('JS bridge accepts only a bounded UUID cache filename, size, and SHA-256', async () => {
  const adapter = await readFile(frontendFiles.adapter, 'utf8')
  assert.match(adapter, /export async function exportNativeBackupFile\(/)
  assert.match(adapter, /cacheFileName: string\s+expectedByteSize: number\s+expectedSha256: string/)
  assert.match(adapter, /64 \* 1024 \* 1024/)
  assert.match(adapter, /registerPlugin<TripBackupFilesPlugin>\('TripBackupFiles'\)/)
  assert.match(adapter, /tripBackupFiles\.saveBackup\(\{\s*cacheFileName: options\.cacheFileName,\s*expectedByteSize: options\.expectedByteSize,\s*expectedSha256: options\.expectedSha256\s*\}\)/)
  assert.doesNotMatch(adapter, /\b(?:data|payload|uri|path):\s*options\./)
})

test('Android registers a picker-only SAF bridge and copies the fixed cache file as a stream', async () => {
  const [activity, plugin, manifest] = await Promise.all([
    readFile(frontendFiles.androidActivity, 'utf8'),
    readFile(frontendFiles.androidPlugin, 'utf8'),
    readFile(frontendFiles.androidManifest, 'utf8')
  ])
  assert.match(activity, /registerPlugin\(TripBackupFilesPlugin\.class\);\s*super\.onCreate/)
  assert.match(plugin, /Intent\.ACTION_CREATE_DOCUMENT/)
  assert.match(plugin, /application\/json/)
  assert.match(plugin, /trip-planner\/mobile-backup-export\/v1/)
  assert.match(plugin, /getCanonicalFile\(\)/)
  assert.match(plugin, /exportRootPath\.startsWith\(cacheRootPath \+ File\.separator\)/)
  assert.match(plugin, /MessageDigest\.getInstance\("SHA-256"\)/)
  assert.match(plugin, /beginExport\(\)/)
  assert.match(plugin, /ioExecutor\.execute\(/)
  assert.match(plugin, /mainHandler\.post\(/)
  assert.match(plugin, /resolver\.openOutputStream\(destination, "w"\)/)
  assert.match(plugin, /cancelled/)
  assert.doesNotMatch(plugin, /DocumentsContract|deletePartialDocument/)
  assert.doesNotMatch(manifest, /READ_EXTERNAL_STORAGE|WRITE_EXTERNAL_STORAGE|MANAGE_EXTERNAL_STORAGE/)
})

test('iOS registers the native document exporter on the active Capacitor scene controller', async () => {
  const ios = await readFile(frontendFiles.iosScene, 'utf8')
  assert.match(ios, /TripPlannerBridgeViewController\(\)/)
  assert.match(ios, /bridge\?\.registerPluginInstance\(TripBackupFilesPlugin\(\)\)/)
  assert.match(ios, /UIDocumentPickerViewController\(forExporting: \[sourceURL\], asCopy: true\)/)
  assert.match(ios, /documentPickerWasCancelled/)
  assert.match(ios, /documentPicker\(_ controller: UIDocumentPickerViewController, didPickDocumentsAt/)
  assert.match(ios, /CryptoKit/)
  assert.match(ios, /DispatchQueue\.global\(qos: \.userInitiated\)/)
  assert.match(ios, /exportRoot\.path\.hasPrefix\(cachePathPrefix\)/)
  assert.match(ios, /stateLock = NSLock\(\)/)
  assert.doesNotMatch(ios, /print\(|CAPLog|NSLog/)
})
