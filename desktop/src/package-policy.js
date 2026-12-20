const fs = require('node:fs')
const path = require('node:path')
const crypto = require('node:crypto')
const { isStrictlyWithinPath, isWithinPath } = require('./deployment-paths')

const PUBLIC_CA_RELATIVE_PATH = '_internal/certifi/cacert.pem'
// certifi 2026.11.20, pinned in backend/requirements-windows-py313.lock.
const PUBLIC_CA_SHA256 = 'BB92C6AC31C92F4F553BFFD6BF093DB02C858C23E111B0B4DF9BAFA3FDBE00D1'
const REQUIRED_RUNTIME_SOURCE_FILES = Object.freeze([
  'backend/desktop_entry.py',
  'backend/app/desktop_configuration.py',
  'backend/app/config.py',
  'backend/app/desktop_runtime.py',
  'backend/requirements-desktop-build.txt',
])

const ICON_SOURCE_FILES = Object.freeze([
  'assets/branding/generate-icons.mjs',
  'assets/branding/trip-planner.svg',
  'assets/branding/trip-planner-preview.png',
  'assets/branding/trip-planner-preview-contact.png',
  'frontend/android/app/src/main/res/mipmap-anydpi-v26/ic_launcher.xml',
  'frontend/android/app/src/main/res/mipmap-anydpi-v26/ic_launcher_round.xml',
  'frontend/android/app/src/main/res/mipmap-anydpi-v33/ic_launcher.xml',
  'frontend/android/app/src/main/res/mipmap-anydpi-v33/ic_launcher_round.xml',
  'frontend/android/app/src/main/res/drawable-v33/ic_launcher_monochrome.xml',
  'frontend/android/app/src/main/res/values/ic_launcher_background.xml',
  'frontend/ios/App/App/Assets.xcassets/AppIcon.appiconset/Contents.json',
  'frontend/ios/App/App/Assets.xcassets/AppIcon.appiconset/AppIcon-512@2x.png',
  ...['mdpi', 'hdpi', 'xhdpi', 'xxhdpi', 'xxxhdpi'].flatMap((density) => [
    `frontend/android/app/src/main/res/mipmap-${density}/ic_launcher.png`,
    `frontend/android/app/src/main/res/mipmap-${density}/ic_launcher_round.png`,
    `frontend/android/app/src/main/res/mipmap-${density}/ic_launcher_foreground.png`,
  ]),
])

const PACKAGE_APP_ALLOWLIST = Object.freeze([
  'package.json',
  'assets/trip-planner.ico',
  'src/backend-manager.js',
  'src/configuration-manager.js',
  'src/deployment-paths.js',
  'src/main.js',
  'src/manager-assets.js',
  'src/manager-view.js',
  'src/preload.js',
  'src/protocol.js',
  'src/security.js',
  'src/source-paths.js',
  'src/workspace-window.js',
  'manager/index.html',
  'manager/manager.css',
  'manager/manager.js',
])

class PackagePolicyError extends Error {
  constructor(code) {
    super(code)
    this.name = 'PackagePolicyError'
    this.code = code
  }
}

function createPackagerIgnore(sourceRoot) {
  return (candidate) => {
    if (candidate === '' || candidate === undefined) return false
    if (typeof candidate !== 'string') return true
    let portable = candidate.replaceAll('\\', '/')
    if (portable.startsWith('/')) portable = portable.slice(1)
    if (!portable || portable.startsWith('/') || path.posix.isAbsolute(portable) || path.win32.isAbsolute(portable)) return true
    const parts = portable.split('/')
    if (parts.some((part) => part === '..' || part === '.' || part === '')) return true
    return !PACKAGE_APP_ALLOWLIST.some((allowed) => allowed === portable || allowed.startsWith(`${portable}/`))
  }
}

function realPath(fsApi, value, code) {
  try {
    const realpath = fsApi.realpathSync.native || fsApi.realpathSync
    return path.resolve(realpath(value))
  } catch {
    throw new PackagePolicyError(code)
  }
}

function statPath(fsApi, value, kind, code) {
  let stats
  try {
    stats = fsApi.statSync(value)
  } catch {
    throw new PackagePolicyError(code)
  }
  if (kind === 'directory' ? !stats.isDirectory() : !stats.isFile()) {
    throw new PackagePolicyError(code)
  }
  return stats
}

function validateFreshPackagerOutput({ outputDir, stageRoot, trustedRoot, protectedRoots = [], fsApi = fs } = {}) {
  if (typeof outputDir !== 'string' || !path.isAbsolute(outputDir)) {
    throw new PackagePolicyError('package_output_invalid')
  }
  if (typeof stageRoot !== 'string' || !path.isAbsolute(stageRoot)) {
    throw new PackagePolicyError('package_stage_invalid')
  }
  if (typeof trustedRoot !== 'string' || !path.isAbsolute(trustedRoot)) {
    throw new PackagePolicyError('package_stage_invalid')
  }
  const hasParentTraversal = (value) => value.replaceAll('\\', '/').split('/').includes('..')
  if (hasParentTraversal(outputDir)) throw new PackagePolicyError('package_output_outside_stage')
  if (hasParentTraversal(stageRoot) || hasParentTraversal(trustedRoot)) {
    throw new PackagePolicyError('package_stage_invalid')
  }

  const output = path.resolve(outputDir)
  const stage = path.resolve(stageRoot)
  const trusted = path.resolve(trustedRoot)
  statPath(fsApi, stage, 'directory', 'package_stage_invalid')
  statPath(fsApi, trusted, 'directory', 'package_stage_invalid')
  const realStage = realPath(fsApi, stage, 'package_stage_invalid')
  const realTrusted = realPath(fsApi, trusted, 'package_stage_invalid')
  if (!isWithinPath(realTrusted, realStage)) throw new PackagePolicyError('package_stage_invalid')
  if (!isStrictlyWithinPath(stage, output)) throw new PackagePolicyError('package_output_outside_stage')
  if (fsApi.existsSync(output)) throw new PackagePolicyError('package_output_not_fresh')

  const parent = path.dirname(output)
  const realParent = realPath(fsApi, parent, 'package_output_invalid')
  const realOutput = path.resolve(realParent, path.basename(output))
  for (const protectedRoot of protectedRoots) {
    if (typeof protectedRoot !== 'string' || !path.isAbsolute(protectedRoot)) {
      throw new PackagePolicyError('package_protected_path_invalid')
    }
    const protectedPath = fsApi.existsSync(protectedRoot)
      ? realPath(fsApi, protectedRoot, 'package_protected_path_invalid')
      : path.resolve(protectedRoot)
    if (isWithinPath(protectedPath, realOutput) || isWithinPath(realOutput, protectedPath)) {
      throw new PackagePolicyError('package_output_protected_path')
    }
  }
  if (!isWithinPath(realStage, realParent)) throw new PackagePolicyError('package_output_outside_stage')
  return output
}

function sha256File(fsApi, filePath) {
  try {
    return crypto.createHash('sha256').update(fsApi.readFileSync(filePath)).digest('hex').toUpperCase()
  } catch {
    throw new PackagePolicyError('resource_file_unreadable')
  }
}

function isForbiddenPayloadName(name) {
  const normalized = name.toLowerCase()
  const isDatabaseOrSidecar = /\.(?:sqlite3?|db)(?:-(?:wal|shm|journal))?$/.test(normalized)
  return normalized === '.env'
    || normalized.startsWith('.env.')
    || normalized.endsWith('.env')
    || isDatabaseOrSidecar
    || normalized.endsWith('.p12')
    || normalized.endsWith('.pfx')
    || normalized.endsWith('.pem')
    || normalized.endsWith('.key')
}

function assertNoSensitivePayload(rootPath, { fsApi = fs, allowPinnedPublicCa = false } = {}) {
  const root = path.resolve(rootPath)
  statPath(fsApi, root, 'directory', 'resource_directory_missing')
  const pending = [root]
  while (pending.length) {
    const current = pending.pop()
    let entries
    try {
      entries = fsApi.readdirSync(current, { withFileTypes: true })
    } catch {
      throw new PackagePolicyError('resource_directory_unreadable')
    }
    for (const entry of entries) {
      const child = path.join(current, entry.name)
      if (entry.isSymbolicLink()) throw new PackagePolicyError('resource_symlink_forbidden')
      if (entry.isDirectory()) pending.push(child)
      else if (entry.isFile()) {
        const relative = path.relative(root, child).split(path.sep).join('/')
        const isPinnedPublicCa = allowPinnedPublicCa
          && relative === PUBLIC_CA_RELATIVE_PATH
          && sha256File(fsApi, child) === PUBLIC_CA_SHA256
        if (isForbiddenPayloadName(entry.name) && !isPinnedPublicCa) {
          throw new PackagePolicyError('forbidden_packaged_payload')
        }
        if (/\.(pem|key)$/i.test(entry.name) && !isPinnedPublicCa) {
          throw new PackagePolicyError('forbidden_packaged_payload')
        }
        if (isPinnedPublicCa) {
          const contents = fsApi.readFileSync(child)
          if (contents.includes(Buffer.from('PRIVATE KEY'))) {
            throw new PackagePolicyError('forbidden_packaged_payload')
          }
        }
      } else throw new PackagePolicyError('resource_entry_invalid')
    }
  }
  return true
}

function validateRuntimeManifest(runtimeDir, { fsApi = fs } = {}) {
  const root = path.resolve(runtimeDir)
  const manifestPath = path.join(root, 'runtime-manifest.json')
  const executablePath = path.join(root, 'trip-backend.exe')
  statPath(fsApi, executablePath, 'file', 'packaged_runtime_missing')
  statPath(fsApi, manifestPath, 'file', 'runtime_manifest_missing')
  let manifest
  try {
    manifest = JSON.parse(fsApi.readFileSync(manifestPath, 'utf8'))
  } catch {
    throw new PackagePolicyError('runtime_manifest_invalid')
  }
  const expectedManifestKeys = ['manifest_schema', 'protocol', 'entry', 'build', 'runtime_distributions']
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)
    || Object.keys(manifest).some((key) => !expectedManifestKeys.includes(key))
    || expectedManifestKeys.some((key) => !Object.hasOwn(manifest, key))) {
    throw new PackagePolicyError('runtime_manifest_invalid')
  }
  if (manifest.manifest_schema !== 1 || manifest.protocol !== 1 || manifest.entry !== 'trip-backend.exe') {
    throw new PackagePolicyError('runtime_manifest_invalid')
  }
  const buildKeys = [
    'git_head', 'git_dirty', 'source_sha256', 'target', 'mode', 'python',
    'pyinstaller', 'pyinstaller_hooks_contrib',
  ]
  if (!manifest.build || typeof manifest.build !== 'object' || Array.isArray(manifest.build)
    || Object.keys(manifest.build).some((key) => !buildKeys.includes(key))
    || buildKeys.some((key) => !Object.hasOwn(manifest.build, key))) {
    throw new PackagePolicyError('runtime_manifest_invalid')
  }
  const build = manifest.build
  if (!/^[0-9a-f]{40}$/i.test(build.git_head)
    || typeof build.git_dirty !== 'boolean'
    || build.target !== 'windows-x64'
    || build.mode !== 'onedir-console'
    || !/^\d+\.\d+\.\d+$/.test(build.python)
    || build.pyinstaller !== '6.22.3'
    || build.pyinstaller_hooks_contrib !== '2026.9') {
    throw new PackagePolicyError('runtime_manifest_invalid')
  }
  const sourceHashes = build.source_sha256
  if (!sourceHashes || typeof sourceHashes !== 'object' || Array.isArray(sourceHashes)
    || Object.keys(sourceHashes).length === 0) {
    throw new PackagePolicyError('runtime_manifest_invalid')
  }
  const normalizedSources = new Map()
  for (const [sourcePath, digest] of Object.entries(sourceHashes)) {
    const portablePath = sourcePath.replaceAll('\\', '/')
    const parts = portablePath.split('/')
    if (!portablePath
      || path.posix.isAbsolute(portablePath)
      || path.win32.isAbsolute(portablePath)
      || parts.some((part) => part === '..' || part === '.' || part === '')) {
      throw new PackagePolicyError('runtime_manifest_invalid')
    }
    if (portablePath !== sourcePath || !/^[0-9a-f]{64}$/i.test(digest)) {
      throw new PackagePolicyError('runtime_manifest_invalid')
    }
    normalizedSources.set(portablePath, digest.toUpperCase())
  }
  if (REQUIRED_RUNTIME_SOURCE_FILES.some((sourcePath) => !normalizedSources.has(sourcePath))
    || ![...normalizedSources.keys()].some((sourcePath) => sourcePath.startsWith('backend/packaging/'))) {
    throw new PackagePolicyError('runtime_manifest_invalid')
  }
  if (!Array.isArray(manifest.runtime_distributions) || manifest.runtime_distributions.length === 0) {
    throw new PackagePolicyError('runtime_manifest_invalid')
  }

  for (const distribution of manifest.runtime_distributions) {
    if (!distribution || typeof distribution !== 'object' || Array.isArray(distribution)
      || Object.keys(distribution).some((key) => !['name', 'version', 'license_ref'].includes(key))
      || !['name', 'version', 'license_ref'].every((key) => Object.hasOwn(distribution, key))
      || typeof distribution.name !== 'string' || !distribution.name
      || typeof distribution.version !== 'string' || !distribution.version
      || typeof distribution.license_ref !== 'string' || !distribution.license_ref) {
      throw new PackagePolicyError('runtime_manifest_invalid')
    }
    const licenseRef = distribution.license_ref.replaceAll('\\', '/')
    if (path.posix.isAbsolute(licenseRef)
      || path.win32.isAbsolute(licenseRef)
      || licenseRef.split('/').some((part) => part === '..' || part === '')) {
      throw new PackagePolicyError('runtime_manifest_invalid')
    }
    const licensePath = path.resolve(root, ...licenseRef.split('/'))
    if (!isWithinPath(root, licensePath)) throw new PackagePolicyError('runtime_manifest_invalid')
    statPath(fsApi, licensePath, 'file', 'runtime_manifest_invalid')
  }
  return Object.freeze(manifest)
}

function listRuntimeSourceFiles(repositoryRoot, { fsApi = fs } = {}) {
  const root = path.resolve(repositoryRoot)
  const backendRoot = path.join(root, 'backend')
  const requiredFiles = [
    path.join(backendRoot, 'desktop_entry.py'),
    path.join(backendRoot, 'requirements-desktop-build.txt'),
  ]
  const result = new Set(requiredFiles.map((filePath) => path.relative(root, filePath).split(path.sep).join('/')))

  function visit(directory, relativeDirectory, predicate) {
    let entries
    try {
      entries = fsApi.readdirSync(directory, { withFileTypes: true })
    } catch {
      throw new PackagePolicyError('runtime_source_root_invalid')
    }
    for (const entry of entries) {
      if (entry.isSymbolicLink()) throw new PackagePolicyError('runtime_source_hash_mismatch')
      if (entry.isDirectory()) {
        if (['__pycache__', 'tests', 'test', 'data', 'build', 'dist', '.cache'].includes(entry.name.toLowerCase())) continue
        visit(path.join(directory, entry.name), `${relativeDirectory}/${entry.name}`, predicate)
      } else if (entry.isFile() && predicate(entry.name)) {
        result.add(`${relativeDirectory}/${entry.name}`)
      } else if (!entry.isFile()) {
        throw new PackagePolicyError('runtime_source_hash_mismatch')
      }
    }
  }

  visit(path.join(backendRoot, 'app'), 'backend/app', (name) => name.toLowerCase().endsWith('.py'))
  visit(path.join(backendRoot, 'packaging'), 'backend/packaging', (name) => {
    const extension = path.extname(name).toLowerCase()
    return ['.py', '.ps1', '.spec', '.txt', '.toml', '.json'].includes(extension)
  })

  return Object.freeze([...result].sort())
}

function verifyRuntimeSourceHashes(manifest, repositoryRoot, { fsApi = fs } = {}) {
  const root = path.resolve(repositoryRoot)
  statPath(fsApi, root, 'directory', 'runtime_source_root_invalid')
  const realRoot = realPath(fsApi, root, 'runtime_source_root_invalid')
  const sourceHashes = manifest?.build?.source_sha256
  if (!sourceHashes || typeof sourceHashes !== 'object' || Array.isArray(sourceHashes)) {
    throw new PackagePolicyError('runtime_source_hash_mismatch')
  }
  const sourcePaths = Object.keys(sourceHashes).sort()
  const expectedSourcePaths = listRuntimeSourceFiles(realRoot, { fsApi })
  if (sourcePaths.length !== expectedSourcePaths.length
    || sourcePaths.some((sourcePath, index) => sourcePath !== expectedSourcePaths[index])) {
    throw new PackagePolicyError('runtime_source_hash_mismatch')
  }
  for (const [sourcePath, expectedHash] of Object.entries(sourceHashes)) {
    const filePath = path.resolve(realRoot, ...sourcePath.split('/'))
    if (!isWithinPath(realRoot, filePath)) throw new PackagePolicyError('runtime_source_hash_mismatch')
    statPath(fsApi, filePath, 'file', 'runtime_source_hash_mismatch')
    const realFile = realPath(fsApi, filePath, 'runtime_source_hash_mismatch')
    if (!isWithinPath(realRoot, realFile) || sha256File(fsApi, realFile) !== expectedHash.toUpperCase()) {
      throw new PackagePolicyError('runtime_source_hash_mismatch')
    }
  }
  return true
}

function createPortablePackagerOptions({
  desktopRoot,
  backendRuntimeDir,
  frontendResourceDir,
  outputDir,
  packagerTempDir,
  appVersion,
} = {}) {
  if (![backendRuntimeDir, frontendResourceDir, outputDir, packagerTempDir].every((value) => typeof value === 'string' && path.isAbsolute(value))) {
    throw new PackagePolicyError('package_option_path_invalid')
  }
  const root = path.resolve(desktopRoot)
  const backendRuntime = path.resolve(backendRuntimeDir)
  const frontendResource = path.resolve(frontendResourceDir)
  const output = path.resolve(outputDir)
  const tempDir = path.resolve(packagerTempDir)
  if (path.basename(backendRuntime) !== 'backend-runtime'
    || path.basename(frontendResource) !== 'frontend-dist') {
    throw new PackagePolicyError('resource_directory_name_invalid')
  }
  if (typeof appVersion !== 'string' || !/^\d+\.\d+\.\d+(?:-[a-z0-9.-]+)?$/i.test(appVersion)) {
    throw new PackagePolicyError('app_version_invalid')
  }
  return Object.freeze({
    dir: root,
    name: '行旅计划',
    executableName: '行旅计划',
    appVersion,
    platform: 'win32',
    arch: 'x64',
    electronVersion: '44.9.1',
    win32metadata: Object.freeze({ CompanyName: '行旅计划项目' }),
    icon: path.join(root, 'assets', 'trip-planner.ico'),
    asar: true,
    prune: true,
    overwrite: false,
    out: output,
    tmpdir: tempDir,
    extraResource: Object.freeze([backendRuntime, frontendResource]),
    ignore: createPackagerIgnore(root),
  })
}

module.exports = {
  PUBLIC_CA_RELATIVE_PATH,
  PUBLIC_CA_SHA256,
  ICON_SOURCE_FILES,
  PACKAGE_APP_ALLOWLIST,
  PackagePolicyError,
  assertNoSensitivePayload,
  createPackagerIgnore,
  createPortablePackagerOptions,
  isForbiddenPayloadName,
  verifyRuntimeSourceHashes,
  listRuntimeSourceFiles,
  validateFreshPackagerOutput,
  validateRuntimeManifest,
}
