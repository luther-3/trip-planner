const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { pathToFileURL } = require('node:url')

const {
  ICON_SOURCE_FILES,
  PACKAGE_APP_ALLOWLIST,
  PackagePolicyError,
  assertNoSensitivePayload,
  createPackagerIgnore,
  createPortablePackagerOptions,
  PUBLIC_CA_RELATIVE_PATH,
  PUBLIC_CA_SHA256,
  listRuntimeSourceFiles,
  verifyRuntimeSourceHashes,
  validateFreshPackagerOutput,
  validateRuntimeManifest,
} = require('../src/package-policy')

const desktopRoot = path.resolve(__dirname, '..')

test('portable packager allowlist contains only runtime host files and every entry exists', () => {
  assert.deepEqual(PACKAGE_APP_ALLOWLIST, [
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
  for (const relativePath of PACKAGE_APP_ALLOWLIST) {
    assert.equal(fs.existsSync(path.join(desktopRoot, relativePath)), true, `missing packaged app file ${relativePath}`)
  }
  for (const relativePath of ICON_SOURCE_FILES) {
    assert.equal(fs.existsSync(path.resolve(desktopRoot, '..', ...relativePath.split('/'))), true, `missing hashed icon source ${relativePath}`)
  }
  const packageBuilder = fs.readFileSync(path.join(desktopRoot, 'scripts', 'package-portable.mjs'), 'utf8')
  assert.match(packageBuilder, /for \(const relativePath of ICON_SOURCE_FILES\)/)
  assert.match(packageBuilder, /const fullPath = path\.join\(repositoryRoot, \.\.\.relativePath\.split\('\/'\)\)/)
  assert.match(packageBuilder, /host_source_sha256: buildHashMap\(/)
})

test('packaged runtime allowlist excludes all host-only process and build helpers', () => {
  for (const relativePath of [
    'scripts/electron-packaged-smoke.js',
    'scripts/package-portable.mjs',
    'scripts/windows-process-query.js',
    'src/package-policy.js',
  ]) {
    assert.equal(PACKAGE_APP_ALLOWLIST.includes(relativePath), false, `${relativePath} must remain host-only`)
  }
})

test('packager ignores all unlisted source, credentials, runtime, tests, and builder files', () => {
  const ignore = createPackagerIgnore(desktopRoot)
  for (const relativePath of ['/../backend/.env', '/node_modules/electron/package.json', '/test/backend-manager.test.js', '/scripts/package-portable.mjs', '/.build-tools/pyinstaller.exe', '/src/unknown.js', '/assets/unknown.svg', 'D:\\outside\\secret.env']) {
    assert.equal(ignore(relativePath), true, `${relativePath} must be excluded`)
  }
  for (const relativePath of ['/package.json', '/assets/trip-planner.ico', '/src/main.js', '/manager/index.html']) {
    assert.equal(ignore(relativePath), false, `${relativePath} must be included`)
  }
  assert.equal(ignore('/src/workspace-window.js'), false, 'the workspace lifecycle helper must be packaged')
  assert.equal(ignore(undefined), false)
})

test('actual Packager userPathFilter receives relative leading-slash names and keeps only allowlisted files', async () => {
  const copyFilterPath = path.join(desktopRoot, 'node_modules', '@electron', 'packager', 'dist', 'copy-filter.js')
  const { userPathFilter } = await import(pathToFileURL(copyFilterPath).href)
  const ignore = createPackagerIgnore(desktopRoot)
  const filter = userPathFilter({
    dir: desktopRoot,
    out: path.join(desktopRoot, 'dist', 'packager-filter-fixture'),
    ignore,
    prune: false,
    quiet: true,
  })
  assert.equal(await filter(path.join(desktopRoot, 'src', 'main.js')), true)
  assert.equal(await filter(path.join(desktopRoot, 'src', 'configuration-manager.js')), true)
  assert.equal(await filter(path.join(desktopRoot, 'src', 'workspace-window.js')), true)
  assert.equal(await filter(path.join(desktopRoot, 'manager', 'index.html')), true)
  assert.equal(await filter(path.join(desktopRoot, 'assets', 'trip-planner.ico')), true)
  assert.equal(await filter(path.join(desktopRoot, 'assets', 'unknown.svg')), false)
  assert.equal(await filter(path.join(desktopRoot, 'test', 'backend-manager.test.js')), false)
  assert.equal(await filter(path.join(desktopRoot, 'package-lock.json')), false)
})

test('runtime source inventory includes the real PowerShell builder and packaging metadata', () => {
  const sourceRoot = path.resolve(desktopRoot, '..')
  const sourceFiles = listRuntimeSourceFiles(sourceRoot)
  for (const relativePath of [
    'backend/app/desktop_configuration.py',
    'backend/packaging/build_runtime.ps1',
    'backend/packaging/trip-backend.spec',
    'backend/packaging/write_runtime_manifest.py',
    'backend/requirements-desktop-build.txt',
  ]) {
    assert.ok(sourceFiles.includes(relativePath), `runtime manifest source inventory omitted ${relativePath}`)
  }
})

test('packager output must be fresh, contained in staging, and disjoint from data roots', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-desktop-packager-policy-'))
  const stageRoot = path.join(root, 'package stage')
  const dataRoot = path.join(root, 'external data')
  const userDataRoot = path.join(root, 'external user data')
  fs.mkdirSync(stageRoot)
  fs.mkdirSync(dataRoot)
  fs.mkdirSync(userDataRoot)
  try {
    assert.throws(
      () => validateFreshPackagerOutput({ outputDir: stageRoot, stageRoot, trustedRoot: root }),
      { code: 'package_output_outside_stage' },
    )
    const output = path.join(stageRoot, 'run-1')
    assert.equal(validateFreshPackagerOutput({
      outputDir: output,
      stageRoot,
      trustedRoot: root,
      protectedRoots: [dataRoot, userDataRoot],
    }), output)

    assert.throws(
      () => validateFreshPackagerOutput({
        outputDir: `${stageRoot}${path.sep}..${path.sep}${path.basename(stageRoot)}${path.sep}traversal`,
        stageRoot,
        trustedRoot: root,
      }),
      { code: 'package_output_outside_stage' },
    )

    assert.throws(
      () => validateFreshPackagerOutput({
        outputDir: path.join(dataRoot, 'package'),
        stageRoot,
        trustedRoot: root,
        protectedRoots: [dataRoot],
      }),
      { code: 'package_output_outside_stage' },
    )

    const existing = path.join(stageRoot, 'existing')
    fs.mkdirSync(existing)
    assert.throws(
      () => validateFreshPackagerOutput({ outputDir: existing, stageRoot, trustedRoot: root }),
      { code: 'package_output_not_fresh' },
    )

    const protectedOverlap = path.join(stageRoot, 'linked-data')
    fs.symlinkSync(dataRoot, protectedOverlap, 'junction')
    assert.throws(
      () => validateFreshPackagerOutput({
        outputDir: path.join(protectedOverlap, 'build'),
        stageRoot,
        trustedRoot: root,
        protectedRoots: [dataRoot],
      }),
      { code: 'package_output_protected_path' },
    )

    if (process.platform === 'win32') {
      const otherDrive = path.parse(stageRoot).root.toLowerCase() === 'c:\\'
        ? 'D:\\outside\\portable'
        : 'C:\\outside\\portable'
      assert.throws(
        () => validateFreshPackagerOutput({ outputDir: otherDrive, stageRoot, trustedRoot: root }),
        { code: 'package_output_outside_stage' },
      )
    }
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('runtime manifest is strict, pinned, and points only to included relative license files', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-desktop-runtime-manifest-'))
  const runtimeDir = path.join(root, 'backend-runtime')
  fs.mkdirSync(path.join(runtimeDir, 'licenses'), { recursive: true })
  fs.writeFileSync(path.join(runtimeDir, 'trip-backend.exe'), 'fixture runtime')
  fs.writeFileSync(path.join(runtimeDir, 'licenses', 'fastapi.txt'), 'MIT')
  const manifest = {
    manifest_schema: 1,
    protocol: 1,
    entry: 'trip-backend.exe',
    build: {
      git_head: '0123456789abcdef0123456789abcdef01234567',
      git_dirty: true,
      source_sha256: {
        'backend/desktop_entry.py': '0'.repeat(64),
        'backend/app/desktop_configuration.py': '5'.repeat(64),
        'backend/app/config.py': '1'.repeat(64),
        'backend/app/desktop_runtime.py': '2'.repeat(64),
        'backend/requirements-desktop-build.txt': '3'.repeat(64),
        'backend/packaging/build_desktop_backend.py': '4'.repeat(64),
      },
      target: 'windows-x64',
      mode: 'onedir-console',
      python: '3.13.5',
      pyinstaller: '6.22.3',
      pyinstaller_hooks_contrib: '2026.9',
    },
    runtime_distributions: [{ name: 'fastapi', version: '0.141.1', license_ref: 'licenses/fastapi.txt' }],
  }
  const manifestPath = path.join(runtimeDir, 'runtime-manifest.json')
  try {
    fs.writeFileSync(manifestPath, JSON.stringify(manifest))
    assert.equal(validateRuntimeManifest(runtimeDir).entry, 'trip-backend.exe')

    fs.writeFileSync(manifestPath, JSON.stringify({
      ...manifest,
      runtime_distributions: [{ ...manifest.runtime_distributions[0], license_ref: '../outside.txt' }],
    }))
    assert.throws(
      () => validateRuntimeManifest(runtimeDir),
      (error) => error instanceof PackagePolicyError && error.code === 'runtime_manifest_invalid',
    )
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('runtime source hashes are checked against the current repository without path traversal', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-desktop-source-hash-'))
  const crypto = require('node:crypto')
  const sourceFiles = {
    'backend/desktop_entry.py': 'entry source',
    'backend/requirements-desktop-build.txt': 'requirements source',
    'backend/app/config.py': 'settings source',
    'backend/app/desktop_runtime.py': 'runtime source',
    'backend/app/pipelines/worker.py': 'business worker source',
    'backend/packaging/build_desktop_backend.py': 'packaging script',
    'backend/packaging/build_runtime.ps1': 'PowerShell packaging builder',
    'backend/packaging/trip_backend.spec': 'packaging spec',
    'backend/packaging/requirements.txt': 'pinned packaging requirements',
    'backend/packaging/build.toml': 'packaging settings',
    'backend/packaging/manifest.json': '{"schema":1}',
  }
  const hashes = {}
  for (const [relativePath, contents] of Object.entries(sourceFiles)) {
    const filePath = path.join(root, ...relativePath.split('/'))
    fs.mkdirSync(path.dirname(filePath), { recursive: true })
    fs.writeFileSync(filePath, contents)
    hashes[relativePath] = crypto.createHash('sha256').update(contents).digest('hex')
  }
  fs.mkdirSync(path.join(root, 'backend', 'app', '__pycache__'), { recursive: true })
  fs.writeFileSync(path.join(root, 'backend', 'app', '__pycache__', 'ignored.py'), 'cache')
  fs.mkdirSync(path.join(root, 'backend', 'app', 'tests'), { recursive: true })
  fs.writeFileSync(path.join(root, 'backend', 'app', 'tests', 'ignored.py'), 'test')
  try {
    assert.equal(verifyRuntimeSourceHashes({ build: { source_sha256: hashes } }, root), true)
    assert.throws(
      () => verifyRuntimeSourceHashes({ build: { source_sha256: { ...hashes, 'backend/desktop_entry.py': '0'.repeat(64) } } }, root),
      { code: 'runtime_source_hash_mismatch' },
    )
    assert.throws(
      () => verifyRuntimeSourceHashes({ build: { source_sha256: { ...hashes, '../secret.env': '0'.repeat(64) } } }, root),
      { code: 'runtime_source_hash_mismatch' },
    )
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('payload audit rejects config, SQLite and key material but allows static frontend assets', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-desktop-payload-audit-'))
  try {
    fs.writeFileSync(path.join(root, 'index.html'), 'static')
    fs.writeFileSync(path.join(root, 'logo.png'), 'static asset')
    assert.equal(assertNoSensitivePayload(root), true)
    fs.writeFileSync(path.join(root, 'trip_planner.sqlite3'), 'not copied')
    assert.throws(
      () => assertNoSensitivePayload(root),
      (error) => error instanceof PackagePolicyError && error.code === 'forbidden_packaged_payload',
    )
    fs.rmSync(path.join(root, 'trip_planner.sqlite3'))
    fs.writeFileSync(path.join(root, 'desktop.env'), 'APP_ACCESS_PASSWORD=not-for-package')
    assert.throws(() => assertNoSensitivePayload(root), { code: 'forbidden_packaged_payload' })
    fs.rmSync(path.join(root, 'desktop.env'))
    fs.writeFileSync(path.join(root, 'knowledge.sqlite3-wal'), 'not copied')
    assert.throws(() => assertNoSensitivePayload(root), { code: 'forbidden_packaged_payload' })
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('only the pinned public certifi CA bundle may be included as PEM material', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-desktop-public-ca-'))
  const caPath = path.join(root, ...PUBLIC_CA_RELATIVE_PATH.split('/'))
  const sourceCaPath = path.resolve(desktopRoot, '..', '.venv', 'Lib', 'site-packages', 'certifi', 'cacert.pem')
  try {
    fs.mkdirSync(path.dirname(caPath), { recursive: true })
    assert.equal(fs.existsSync(sourceCaPath), true)
    fs.copyFileSync(sourceCaPath, caPath)
    assert.equal(assertNoSensitivePayload(root, { allowPinnedPublicCa: true }), true)
    assert.equal(fs.statSync(caPath).isFile(), true)
    assert.equal(PUBLIC_CA_SHA256.length, 64)

    const arbitrary = path.join(root, '_internal', 'other.pem')
    fs.writeFileSync(arbitrary, '-----BEGIN CERTIFICATE-----\nnot the pinned source\n')
    assert.throws(
      () => assertNoSensitivePayload(root, { allowPinnedPublicCa: true }),
      { code: 'forbidden_packaged_payload' },
    )
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('portable packager options pin Windows x64 and satisfy installed metadata inference', async () => {
  const options = createPortablePackagerOptions({
    desktopRoot,
    backendRuntimeDir: path.join(desktopRoot, 'build', 'runtime-test', 'backend-runtime'),
    frontendResourceDir: path.join(desktopRoot, 'build', 'package-test', 'frontend-dist'),
    outputDir: path.join(desktopRoot, 'dist', 'portable-test'),
    packagerTempDir: path.join(desktopRoot, 'build', 'package-test', 'packager-temp'),
    appVersion: '0.1.0',
  })
  assert.equal(options.dir, desktopRoot)
  assert.equal(options.name, '行旅计划')
  assert.equal(options.executableName, '行旅计划')
  assert.equal(options.platform, 'win32')
  assert.equal(options.arch, 'x64')
  assert.equal(options.electronVersion, '44.9.1')
  assert.deepEqual(options.win32metadata, { CompanyName: '行旅计划项目' })
  assert.equal(options.asar, true)
  assert.equal(options.prune, true)
  assert.equal(options.overwrite, false)
  assert.deepEqual(options.extraResource, [
    path.join(desktopRoot, 'build', 'runtime-test', 'backend-runtime'),
    path.join(desktopRoot, 'build', 'package-test', 'frontend-dist'),
  ])
  assert.equal(options.icon, path.join(desktopRoot, 'assets', 'trip-planner.ico'))
  assert.equal(typeof options.ignore, 'function')

  const packageJson = JSON.parse(fs.readFileSync(path.join(desktopRoot, 'package.json'), 'utf8'))
  assert.equal(Object.hasOwn(packageJson, 'author'), false)
  const inferModulePath = path.join(desktopRoot, 'node_modules', '@electron', 'packager', 'dist', 'infer.js')
  const { getMetadataFromPackageJSON } = await import(pathToFileURL(inferModulePath).href)
  const inferredMetadata = await getMetadataFromPackageJSON(['win32'], options, desktopRoot)
  assert.deepEqual(inferredMetadata, {})
})
