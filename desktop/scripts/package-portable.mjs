import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { packager } from '@electron/packager'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const repositoryRoot = path.resolve(desktopRoot, '..')
const buildRoot = path.join(desktopRoot, 'build')
const packageOutputRoot = path.join(desktopRoot, 'dist')
const frontendDistSource = path.join(repositoryRoot, 'frontend', 'dist')
const packageJson = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'package.json'), 'utf8'))
const packagerPackage = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'node_modules', '@electron', 'packager', 'package.json'), 'utf8'))
const electronPackage = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'node_modules', 'electron', 'package.json'), 'utf8'))
const {
  ICON_SOURCE_FILES,
  PACKAGE_APP_ALLOWLIST,
  assertNoSensitivePayload,
  createPortablePackagerOptions,
  validateFreshPackagerOutput,
  validateRuntimeManifest,
  verifyRuntimeSourceHashes,
} = require('../src/package-policy.js')
const { isStrictlyWithinPath } = require('../src/deployment-paths.js')

const BUILD_ONLY_SOURCE_FILES = Object.freeze([
  'package-lock.json',
  'scripts/qa-python-runtime.js',
  'scripts/windows-process-query.js',
  'src/package-policy.js',
  'scripts/package-portable.mjs',
])

function safeFailureCode(error) {
  return typeof error?.code === 'string' && /^[a-z0-9_]{1,64}$/.test(error.code)
    ? error.code
    : 'package_failed'
}

function parseBackendRuntimeArg(argv) {
  let selected = null
  for (let index = 0; index < argv.length; index += 1) {
    if (argv[index] !== '--backend-runtime') continue
    if (selected !== null || index + 1 >= argv.length) throw Object.assign(new Error(), { code: 'backend_runtime_argument_invalid' })
    selected = argv[index + 1]
    index += 1
  }
  if (!selected || !path.isAbsolute(selected)) throw Object.assign(new Error(), { code: 'backend_runtime_argument_invalid' })
  return path.resolve(selected)
}

function requireDirectory(directory, errorCode) {
  try {
    if (!fs.statSync(directory).isDirectory()) throw new Error()
  } catch {
    throw Object.assign(new Error(), { code: errorCode })
  }
  return fs.realpathSync.native(directory)
}

function requireFile(filePath, errorCode) {
  try {
    if (!fs.statSync(filePath).isFile()) throw new Error()
  } catch {
    throw Object.assign(new Error(), { code: errorCode })
  }
  return fs.realpathSync.native(filePath)
}

function sha256(filePath) {
  return crypto.createHash('sha256').update(fs.readFileSync(filePath)).digest('hex').toUpperCase()
}

function listFiles(root, relative = '') {
  const output = []
  for (const entry of fs.readdirSync(path.join(root, relative), { withFileTypes: true })) {
    const relativePath = relative ? path.join(relative, entry.name) : entry.name
    const fullPath = path.join(root, relativePath)
    if (entry.isSymbolicLink()) throw Object.assign(new Error(), { code: 'resource_symlink_forbidden' })
    if (entry.isDirectory()) output.push(...listFiles(root, relativePath))
    else if (entry.isFile()) output.push(relativePath.split(path.sep).join('/'))
    else throw Object.assign(new Error(), { code: 'resource_entry_invalid' })
  }
  return output.sort()
}

function gitMetadata() {
  let head
  let dirtyOutput
  try {
    head = execFileSync('git', ['rev-parse', 'HEAD'], {
      cwd: repositoryRoot,
      encoding: 'utf8',
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
      timeout: 10000,
    }).trim()
    dirtyOutput = execFileSync('git', [
      'status', '--porcelain', '--untracked-files=all', '--',
      ...PACKAGE_APP_ALLOWLIST.map((file) => path.join('desktop', file)),
      ...BUILD_ONLY_SOURCE_FILES.map((file) => path.join('desktop', file)),
      ...ICON_SOURCE_FILES,
    ], {
      cwd: repositoryRoot,
      encoding: 'utf8',
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
      timeout: 10000,
    })
  } catch {
    throw Object.assign(new Error(), { code: 'build_provenance_unavailable' })
  }
  if (!/^[0-9a-f]{40}$/i.test(head)) throw Object.assign(new Error(), { code: 'build_provenance_unavailable' })
  return { head, dirty: Boolean(dirtyOutput.trim()) }
}

function buildHashMap(desktopPaths) {
  const result = {}
  for (const relativePath of desktopPaths) {
    const fullPath = path.join(desktopRoot, ...relativePath.split('/'))
    requireFile(fullPath, 'host_source_missing')
    result[relativePath] = sha256(fullPath)
  }
  for (const relativePath of ICON_SOURCE_FILES) {
    const fullPath = path.join(repositoryRoot, ...relativePath.split('/'))
    requireFile(fullPath, 'host_source_missing')
    result[relativePath] = sha256(fullPath)
  }
  return Object.fromEntries(Object.entries(result).sort(([left], [right]) => left.localeCompare(right)))
}

function copyFrontendDist(frontendDist, stageRoot) {
  const frontendResourceDir = path.join(stageRoot, 'frontend-dist')
  fs.cpSync(frontendDist, frontendResourceDir, {
    recursive: true,
    errorOnExist: true,
    force: false,
    dereference: false,
  })
  return frontendResourceDir
}

function createPortableManifest(appDirectory, runtimeManifest, git) {
  const fileEntries = []
  for (const relativePath of listFiles(appDirectory)) {
    const fullPath = path.join(appDirectory, ...relativePath.split('/'))
    fileEntries.push({ path: relativePath, bytes: fs.statSync(fullPath).size, sha256: sha256(fullPath) })
  }
  const electronLicense = path.join(appDirectory, 'LICENSE')
  requireFile(electronLicense, 'electron_license_missing')
  const runtimeLicenseRefs = runtimeManifest.runtime_distributions.map((distribution) => ({
    name: distribution.name,
    version: distribution.version,
    path: `resources/backend-runtime/${distribution.license_ref.replaceAll('\\', '/')}`,
  }))
  const totalBytes = fileEntries.reduce((sum, entry) => sum + entry.bytes, 0)
  return {
    manifest_schema: 1,
    product: '行旅计划',
    app_version: packageJson.version,
    target: 'windows-x64-portable',
    built_at_utc: new Date().toISOString(),
    build: {
      git_head: git.head,
      git_dirty: git.dirty,
      electron: electronPackage.version,
      electron_packager: packagerPackage.version,
      node: process.version,
      backend: runtimeManifest.build,
      host_source_sha256: buildHashMap([...PACKAGE_APP_ALLOWLIST, ...BUILD_ONLY_SOURCE_FILES].sort()),
      total_bytes: totalBytes,
      payload_file_count: fileEntries.length,
      payload_files: fileEntries,
      manifest_file_excluded: true,
    },
    licenses: {
      electron: 'LICENSE',
      backend_runtime_manifest: 'resources/backend-runtime/runtime-manifest.json',
      backend_distributions: runtimeLicenseRefs,
    },
  }
}

async function main() {
  if (process.platform !== 'win32' || process.arch !== 'x64') {
    throw Object.assign(new Error(), { code: 'windows_x64_build_host_required' })
  }
  if (electronPackage.version !== '44.9.1' || packagerPackage.version !== '20.3.0') {
    throw Object.assign(new Error(), { code: 'packager_version_mismatch' })
  }

  const backendRuntimeArg = parseBackendRuntimeArg(process.argv.slice(2))
  fs.mkdirSync(buildRoot, { recursive: true })
  const realBuildRoot = requireDirectory(buildRoot, 'build_stage_missing')
  const backendRuntimeDir = requireDirectory(backendRuntimeArg, 'backend_runtime_missing')
  if (path.basename(backendRuntimeDir) !== 'backend-runtime'
    || !isStrictlyWithinPath(realBuildRoot, backendRuntimeDir)) {
    throw Object.assign(new Error(), { code: 'backend_runtime_outside_stage' })
  }
  requireFile(path.join(backendRuntimeDir, 'trip-backend.exe'), 'backend_runtime_missing')
  const runtimeManifest = validateRuntimeManifest(backendRuntimeDir)
  verifyRuntimeSourceHashes(runtimeManifest, repositoryRoot)
  assertNoSensitivePayload(backendRuntimeDir, { allowPinnedPublicCa: true })

  const realFrontendDist = requireDirectory(frontendDistSource, 'frontend_dist_missing')
  requireFile(path.join(realFrontendDist, 'index.html'), 'frontend_dist_missing')
  assertNoSensitivePayload(realFrontendDist)

  const packageStage = fs.mkdtempSync(path.join(buildRoot, 'packager-'))
  const frontendResourceDir = copyFrontendDist(realFrontendDist, packageStage)
  const packagerTempDir = path.join(packageStage, 'temp')
  fs.mkdirSync(packagerTempDir)

  fs.mkdirSync(packageOutputRoot, { recursive: true })
  const outputDir = path.join(packageOutputRoot, `portable-${Date.now()}-${crypto.randomUUID().slice(0, 8)}`)
  validateFreshPackagerOutput({
    outputDir,
    stageRoot: packageOutputRoot,
    trustedRoot: desktopRoot,
    protectedRoots: [buildRoot],
  })
  fs.mkdirSync(outputDir)

  const options = createPortablePackagerOptions({
    desktopRoot,
    backendRuntimeDir,
    frontendResourceDir,
    outputDir,
    packagerTempDir,
    appVersion: packageJson.version,
  })
  const appPaths = await packager(options)
  if (!Array.isArray(appPaths) || appPaths.length !== 1) {
    throw Object.assign(new Error(), { code: 'packager_output_invalid' })
  }
  const appDirectory = path.resolve(appPaths[0])
  const realOutputDir = fs.realpathSync.native(outputDir)
  const realAppDirectory = fs.realpathSync.native(appDirectory)
  if (!isStrictlyWithinPath(realOutputDir, realAppDirectory)) {
    throw Object.assign(new Error(), { code: 'packager_output_invalid' })
  }
  requireFile(path.join(appDirectory, '行旅计划.exe'), 'packaged_executable_missing')
  requireFile(path.join(appDirectory, 'resources', 'app.asar'), 'packaged_app_missing')
  requireFile(path.join(appDirectory, 'resources', 'backend-runtime', 'trip-backend.exe'), 'packaged_backend_missing')
  requireFile(path.join(appDirectory, 'resources', 'backend-runtime', 'runtime-manifest.json'), 'packaged_backend_manifest_missing')
  requireFile(path.join(appDirectory, 'resources', 'frontend-dist', 'index.html'), 'packaged_frontend_missing')
  for (const distribution of runtimeManifest.runtime_distributions) {
    requireFile(
      path.join(appDirectory, 'resources', 'backend-runtime', ...distribution.license_ref.replaceAll('\\', '/').split('/')),
      'packaged_runtime_license_missing',
    )
  }
  assertNoSensitivePayload(path.join(appDirectory, 'resources', 'backend-runtime'), { allowPinnedPublicCa: true })
  assertNoSensitivePayload(path.join(appDirectory, 'resources', 'frontend-dist'))

  const manifest = createPortableManifest(appDirectory, runtimeManifest, gitMetadata())
  fs.writeFileSync(path.join(appDirectory, 'portable-manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`, {
    encoding: 'utf8',
    flag: 'wx',
  })
  console.log(`Packaged directory: ${appDirectory}`)
  console.log(`Portable manifest: ${path.join(appDirectory, 'portable-manifest.json')}`)
}

main().catch((error) => {
  console.error(`Portable packaging failed: ${safeFailureCode(error)}`)
  process.exitCode = 1
})
