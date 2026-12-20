const assert = require('node:assert/strict')
const childProcess = require('node:child_process')
const crypto = require('node:crypto')
const fs = require('node:fs')
const http = require('node:http')
const net = require('node:net')
const os = require('node:os')
const path = require('node:path')

delete process.env.ELECTRON_RUN_AS_NODE
delete process.env.NODE_OPTIONS

const REPOSITORY_ROOT = path.resolve(__dirname, '..', '..')
const DESKTOP_ROOT = path.join(REPOSITORY_ROOT, 'desktop')
const ELECTRON = require(path.join(REPOSITORY_ROOT, 'frontend', 'node_modules', 'playwright'))._electron
const FIXTURE_PASSWORD = 'd1-packaged-qa-only-password'
const FIXTURE_TEXT = 'D1 packaged upgrade fixture: West Lake evening walk'
const SETUP_LLM_KEY = 'packaged-fake-llm-key-not-real'
const SETUP_AMAP_KEY = 'packaged-fake-amap-key-not-real'
const ROTATED_LLM_KEY = 'packaged-fake-rotated-llm-key-not-real'
const SETUP_EXTRACTION_KEY = 'packaged-fake-extraction-key-not-real'
const SETUP_OCR_KEY = 'packaged-fake-ocr-key-not-real'
const PUBLIC_HEALTH_CAPABILITIES = Object.freeze([
  'audit_enabled', 'restaurant_enabled', 'ticket_enabled', 'readiness_enabled',
  'hotel_thin_flow_enabled', 'trip_plan_async',
])
const EXPECTED_FIXTURE_JOBS = Object.freeze([
  Object.freeze({ job_type: 'knowledge_extract', status: 'cancelled', cancel_requested: true, input_type: 'text' }),
  Object.freeze({ job_type: 'knowledge_ocr', status: 'cancelled', cancel_requested: true, input_type: 'images' }),
])
const { isStrictlyWithinPath, isWithinPath } = require('../src/deployment-paths')
const { validateRuntimeManifest, verifyRuntimeSourceHashes } = require('../src/package-policy')
const { createQaPythonEnvironment, resolveQaPythonRuntime } = require('./qa-python-runtime')
const { parseQaFixtureResult, requireQaPythonSuccess, runQaPythonProcess } = require('./qa-python-runner')
const { encodePowerShellCommand, parsePowerShellJson } = require('./windows-process-query')
const EVIDENCE_ROOT = path.resolve(
  process.env.TRIP_DESKTOP_EVIDENCE_DIR
    || path.join(process.env.LOCALAPPDATA || os.tmpdir(), 'TripPlanner', 'M0Toolchain', 'logs'),
)
if (isWithinPath(EVIDENCE_ROOT, REPOSITORY_ROOT)
  || isWithinPath(REPOSITORY_ROOT, EVIDENCE_ROOT)
  || path.parse(EVIDENCE_ROOT).root === EVIDENCE_ROOT) {
  throw Object.assign(new Error(), { code: 'evidence_directory_not_external' })
}

fs.mkdirSync(EVIDENCE_ROOT, { recursive: true })
const EVIDENCE_DIR = fs.mkdtempSync(path.join(EVIDENCE_ROOT, `desktop-d1-packaged-${Date.now()}-`))
const EVIDENCE_REPORT = path.join(EVIDENCE_DIR, 'result.json')
let QA_ENV_ROOT = null
const evidence = {
  suite: 'desktop-d1-packaged-electron',
  startedAt: new Date().toISOString(),
  finishedAt: null,
  outcome: 'running',
  currentStage: 'runtime_validation',
  packageManifestValid: false,
  runtimeManifestValid: false,
  isolation: {
    packageCopiedOutsideRepository: false,
    temporaryInstallDirectories: true,
    temporaryConfigAndUserData: true,
    temporaryExternalDataRoots: true,
    noRealProviderConfigured: true,
    providerParametersAreFake: true,
    non8000PortsOnly: true,
    formalDatabaseRead: false,
  },
  results: [],
  screenshots: [],
  diagnostics: {},
  failure: null,
}

function safeErrorCode(error) {
  return typeof error?.code === 'string' && /^[a-z0-9_]{1,64}$/.test(error.code)
    ? error.code
    : 'packaged_smoke_failed'
}

function safeFailureSummary(error) {
  let message = String(error && error.message ? error.message : 'packaged_smoke_failed')
  for (const secret of [
    FIXTURE_PASSWORD, SETUP_LLM_KEY, SETUP_AMAP_KEY, ROTATED_LLM_KEY,
    SETUP_EXTRACTION_KEY, SETUP_OCR_KEY,
  ]) {
    message = message.replaceAll(secret, '[redacted]')
  }
  message = message.replace(/(?:[A-Za-z]:\\[^\r\n]+)/g, '[local path]').slice(0, 1200)
  return {
    name: error && error.name ? String(error.name).slice(0, 80) : 'Error',
    message,
  }
}

function parsePackageDir(argv) {
  let selected = null
  for (let index = 0; index < argv.length; index += 1) {
    if (argv[index] !== '--package-dir') continue
    if (selected !== null || index + 1 >= argv.length) throw Object.assign(new Error(), { code: 'package_argument_invalid' })
    selected = argv[index + 1]
    index += 1
  }
  if (!selected || !path.isAbsolute(selected)) throw Object.assign(new Error(), { code: 'package_argument_invalid' })
  return path.resolve(selected)
}

function listPackageFiles(rootPath) {
  const root = path.resolve(rootPath)
  const files = []
  const pending = [{ absolute: root, relative: '' }]
  while (pending.length) {
    const current = pending.pop()
    let children
    try { children = fs.readdirSync(current.absolute, { withFileTypes: true }) }
    catch { throw Object.assign(new Error(), { code: 'packaged_directory_unreadable' }) }
    for (const entry of children) {
      const absolute = path.join(current.absolute, entry.name)
      const relative = current.relative ? `${current.relative}/${entry.name}` : entry.name
      if (entry.isSymbolicLink()) throw Object.assign(new Error(), { code: 'packaged_symlink_forbidden' })
      if (entry.isDirectory()) pending.push({ absolute, relative })
      else if (entry.isFile()) files.push(relative)
      else throw Object.assign(new Error(), { code: 'packaged_entry_invalid' })
    }
  }
  return files.sort()
}

function validatePackage(packageDir) {
  let rootStats
  try { rootStats = fs.lstatSync(packageDir) }
  catch { throw Object.assign(new Error(), { code: 'packaged_resource_missing' }) }
  if (!rootStats.isDirectory() || rootStats.isSymbolicLink()) {
    throw Object.assign(new Error(), { code: 'packaged_resource_missing' })
  }
  const actualFiles = listPackageFiles(packageDir)
  const executable = path.join(packageDir, '行旅计划.exe')
  const manifestPath = path.join(packageDir, 'portable-manifest.json')
  for (const relativePath of [
    '行旅计划.exe', 'portable-manifest.json',
    'resources/backend-runtime/trip-backend.exe', 'resources/frontend-dist/index.html',
  ]) {
    if (!actualFiles.includes(relativePath)) throw Object.assign(new Error(), { code: 'packaged_resource_missing' })
  }
  let manifest
  try {
    manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'))
  } catch {
    throw Object.assign(new Error(), { code: 'packaged_manifest_invalid' })
  }
  if (manifest.manifest_schema !== 1
    || manifest.target !== 'windows-x64-portable'
    || !manifest.build
    || manifest.build.electron !== '44.9.1'
    || manifest.build.electron_packager !== '20.3.0'
    || !Array.isArray(manifest.build.payload_files)
    || manifest.build.payload_file_count !== manifest.build.payload_files.length
    || manifest.build.manifest_file_excluded !== true) {
    throw Object.assign(new Error(), { code: 'packaged_manifest_invalid' })
  }
  const entries = new Set()
  const manifestFiles = []
  let listedBytes = 0
  for (const item of manifest.build.payload_files) {
    if (!item || typeof item.path !== 'string' || !Number.isSafeInteger(item.bytes)
      || item.bytes < 0 || !/^[0-9A-F]{64}$/.test(item.sha256)) {
      throw Object.assign(new Error(), { code: 'packaged_manifest_invalid' })
    }
    const parts = item.path.split('/')
    if (!item.path || item.path.includes('\\') || path.posix.isAbsolute(item.path)
      || path.win32.isAbsolute(item.path) || parts.some((part) => !part || part === '.' || part === '..')
      || entries.has(item.path) || item.path === 'portable-manifest.json') {
      throw Object.assign(new Error(), { code: 'packaged_manifest_invalid' })
    }
    entries.add(item.path)
    listedBytes += item.bytes
    const filePath = path.resolve(packageDir, ...item.path.split('/'))
    if (!isStrictlyWithinPath(packageDir, filePath)) {
      throw Object.assign(new Error(), { code: 'packaged_manifest_invalid' })
    }
    manifestFiles.push({ item, filePath })
  }
  const payloadFiles = actualFiles.filter((relative) => relative !== 'portable-manifest.json')
  if (payloadFiles.length !== entries.size || payloadFiles.some((relative) => !entries.has(relative))
    || !Number.isSafeInteger(listedBytes) || !Number.isSafeInteger(manifest.build.total_bytes)
    || listedBytes !== manifest.build.total_bytes) {
    throw Object.assign(new Error(), { code: 'packaged_manifest_inventory_mismatch' })
  }
  for (const { item, filePath } of manifestFiles) {
    let fileStats
    try { fileStats = fs.lstatSync(filePath) }
    catch { throw Object.assign(new Error(), { code: 'packaged_manifest_invalid' }) }
    if (!fileStats.isFile() || fileStats.isSymbolicLink()) {
      throw Object.assign(new Error(), { code: 'packaged_manifest_invalid' })
    }
    if (fileStats.size !== item.bytes || digest(filePath) !== item.sha256) {
      throw Object.assign(new Error(), { code: 'packaged_manifest_hash_mismatch' })
    }
  }
  return { executable, manifest }
}

function digest(filePath) {
  return crypto.createHash('sha256').update(fs.readFileSync(filePath)).digest('hex').toUpperCase()
}

function makeElectronEnvironment() {
  const allowed = [
    'APPDATA', 'HOMEDRIVE', 'HOMEPATH', 'LOCALAPPDATA', 'PATH', 'SYSTEMROOT',
    'TEMP', 'TMP', 'USERPROFILE', 'WINDIR',
  ]
  const environment = {}
  for (const key of allowed) {
    if (typeof process.env[key] === 'string') environment[key] = process.env[key]
  }
  delete environment.ELECTRON_RUN_AS_NODE
  delete environment.NODE_OPTIONS
  delete environment.PYTHONPATH
  delete environment.PYTHONHOME
  delete environment.VIRTUAL_ENV
  delete environment.TRIP_PLANNER_ENV_FILE
  delete environment.OPENAI_API_KEY
  delete environment.LLM_API_KEY
  delete environment.AMAP_API_KEY
  return environment
}

function createIsolatedRoot() {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'trip planner D1 packaged -'))
  const testRoot = path.join(base, '隔离 行旅计划 portable QA')
  fs.mkdirSync(testRoot)
  assert.equal(isWithinPath(REPOSITORY_ROOT, testRoot), false)
  assert.equal(isWithinPath(testRoot, REPOSITORY_ROOT), false)
  assert.match(path.basename(testRoot), /[\u3400-\u9fff]/)
  assert.match(path.basename(testRoot), / /)
  evidence.isolation.packageCopiedOutsideRepository = true
  return { base, testRoot }
}

function copyPackage(packageDir, installDir) {
  assert.equal(fs.existsSync(installDir), false)
  fs.cpSync(packageDir, installDir, { recursive: true, errorOnExist: true, force: false, dereference: false })
  assert.equal(fs.existsSync(path.join(installDir, '行旅计划.exe')), true)
}

function freeLoopbackPort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const selected = server.address().port
      server.close((error) => error ? reject(error) : resolve(selected))
    })
  })
}

function openHeldPort(port) {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.once('error', reject)
    server.listen(port, '127.0.0.1', () => resolve(server))
  })
}

function portConnects(port, timeout = 500) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: '127.0.0.1', port, timeout })
    socket.once('connect', () => {
      socket.destroy()
      resolve(true)
    })
    socket.once('timeout', () => {
      socket.destroy()
      resolve(false)
    })
    socket.once('error', () => resolve(false))
  })
}

async function waitForPortClosed(port, timeout = 12000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    if (!(await portConnects(port, 250))) return
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  throw Object.assign(new Error(), { code: 'owned_listener_still_open' })
}

function queryPowerShellJson(script) {
  const encoded = encodePowerShellCommand(script)
  const output = childProcess.execFileSync('powershell.exe', [
    '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encoded,
  ], {
    encoding: 'utf8',
    windowsHide: true,
    timeout: 15000,
    stdio: ['ignore', 'pipe', 'pipe'],
  }).trim()
  return parsePowerShellJson(output)
}

function directChildren(parentPid) {
  assert.ok(Number.isInteger(parentPid) && parentPid > 0)
  const script = [
    `$parentPid = ${parentPid}`,
    '$items = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $parentPid" |',
    '  Select-Object @{Name="pid";Expression={$_.ProcessId}}, Name, ExecutablePath, CommandLine)',
    'if ($items.Count -eq 0) { "[]" } else { ConvertTo-Json -InputObject $items -Compress -Depth 3 }',
  ].join('\n')
  return queryPowerShellJson(script)
}

function classifyPackagedBackendCommand(record) {
  const commandLine = String(record && record.CommandLine || '')
  const executableIndex = commandLine.toLowerCase().lastIndexOf('trip-backend.exe')
  if (executableIndex < 0) return 'other'
  const trailingArgs = commandLine.slice(executableIndex + 'trip-backend.exe'.length)
  const match = trailingArgs.match(/^\s*["']?\s*(inspect|control|serve)(?:\s|$)/i)
  return match ? match[1].toLowerCase() : 'other'
}

function packagedBackendChildren(parentPid, installRoot) {
  const expectedRoot = path.join(installRoot, 'resources', 'backend-runtime')
  return directChildren(parentPid).filter((item) => item.Name?.toLowerCase() === 'trip-backend.exe'
    && item.ExecutablePath
    && isStrictlyWithinPath(expectedRoot, item.ExecutablePath))
    .map((item) => ({ ...item, command: classifyPackagedBackendCommand(item) }))
}

function packagedBackendChildCounts(parentPid, installRoot) {
  const counts = { serve: 0, control: 0, inspect: 0, other: 0 }
  for (const child of packagedBackendChildren(parentPid, installRoot)) counts[child.command] += 1
  return counts
}

function assertPackagedBackendChildCounts(parentPid, installRoot, expected, label) {
  const actual = packagedBackendChildCounts(parentPid, installRoot)
  evidence.diagnostics.packagedBackendChildCounts = evidence.diagnostics.packagedBackendChildCounts || {}
  evidence.diagnostics.packagedBackendChildCounts[label] = { ...actual }
  assert.deepEqual(actual, expected, `${label}: owned packaged backend command counts`)
  return actual
}

function serviceChildren(parentPid, installRoot) {
  return packagedBackendChildren(parentPid, installRoot).filter((item) => item.command === 'serve')
}

function processByPid(pid) {
  assert.ok(Number.isInteger(pid) && pid > 0)
  const script = [
    `$targetPid = ${pid}`,
    '$item = Get-CimInstance Win32_Process -Filter "ProcessId = $targetPid" | Select-Object @{Name="pid";Expression={$_.ProcessId}}, Name, ExecutablePath',
    'if ($null -eq $item) { "[]" } else { ConvertTo-Json -InputObject $item -Compress -Depth 3 }',
  ].join('\n')
  return queryPowerShellJson(script)
}

async function waitForServiceGone(pid, installRoot, timeout = 15000) {
  const expectedRoot = path.join(installRoot, 'resources', 'backend-runtime')
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const records = processByPid(pid)
    if (!records.some((item) => item.Name?.toLowerCase() === 'trip-backend.exe'
      && item.ExecutablePath
      && isStrictlyWithinPath(expectedRoot, item.ExecutablePath))) return
    await new Promise((resolve) => setTimeout(resolve, 200))
  }
  throw Object.assign(new Error(), { code: 'owned_backend_still_alive' })
}

async function waitForPackagedBackendChildrenGone(parentPid, installRoot, timeout = 15000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    if (packagedBackendChildren(parentPid, installRoot).length === 0) return
    await new Promise((resolve) => setTimeout(resolve, 200))
  }
  throw Object.assign(new Error(), { code: 'owned_backend_helper_still_alive' })
}

async function exitPackagedManagerNormally(app, managerPage, {
  origin, port, servePid, parentPid, installRoot, stage,
}) {
  evidence.currentStage = `${stage}_normal_exit`
  assert.equal(await managerPage.locator('#discard-configuration').isDisabled(), true)
  const closed = waitForAppClose(app)
  await managerPage.getByRole('button', { name: '退出并停止服务' }).click()
  await closed
  await waitForPortClosed(port)
  await waitForServiceGone(servePid, installRoot)
  await waitForPackagedBackendChildrenGone(parentPid, installRoot)
  assertPackagedBackendChildCounts(parentPid, installRoot, { serve: 0, control: 0, inspect: 0, other: 0 }, stage)
  if (origin) assert.equal(await portConnects(port), false)
}

function writeConfig(userDataDir, dataDir, port) {
  assert.notEqual(port, 8000)
  const configPath = path.join(userDataDir, 'config', 'desktop.env')
  fs.mkdirSync(path.dirname(configPath), { recursive: true })
  const values = {
    APP_ENV: 'production',
    APP_ACCESS_PASSWORD: FIXTURE_PASSWORD,
    APP_DATA_DIR: path.resolve(dataDir),
    APP_ENABLE_DOCS: 'false',
    APP_COOKIE_SECURE: 'false',
    HOST: '127.0.0.1',
    PORT: String(port),
    MOBILE_ENABLED: 'false',
    JOB_WORKER_ENABLED: 'false',
    KNOWLEDGE_WORKER_ENABLED: 'false',
    KNOWLEDGE_ENABLE_IMAGE_UPLOAD: 'false',
    AUDIT_ENABLED: 'false',
    READINESS_ENABLED: 'false',
    RESTAURANT_ENABLED: 'false',
    TICKET_ENABLED: 'false',
    HOTEL_ENABLED: 'false',
    HOTEL_ENABLE_IMAGE_UPLOAD: 'false',
    HOTEL_LIST_ENABLED: 'false',
    HOTEL_THIN_FLOW_ENABLED: 'false',
  }
  fs.writeFileSync(configPath, `${Object.entries(values).map(([key, value]) => `${key}=${value}`).join('\n')}\n`, 'utf8')
  return configPath
}

function writeEmptyExistingDatabase(dataDir) {
  fs.mkdirSync(dataDir, { recursive: true })
  const databasePath = path.join(dataDir, 'trip_planner.sqlite3')
  fs.writeFileSync(databasePath, Buffer.alloc(0), { flag: 'wx' })
  return databasePath
}

function defaultUserDataConfig(userDataDir) {
  return path.join(userDataDir, 'config', 'desktop.env')
}

function assertStoredFrontendPath(configPath, frontendPath) {
  const escapedPath = path.resolve(frontendPath).replace(/\\/g, '\\\\').replace(/'/g, "\\'")
  const expectedLine = `APP_FRONTEND_DIST='${escapedPath}'`
  const lines = fs.readFileSync(configPath, 'utf8').split(/\r?\n/)
  assert.ok(lines.includes(expectedLine), 'the external config should retain its original bundled frontend path')
}

async function launchDesktop(executable, userDataDir, configPath = null) {
  const args = ['--trip-user-data-dir', path.resolve(userDataDir)]
  if (configPath) args.push('--trip-config', path.resolve(configPath))
  return ELECTRON.launch({
    executablePath: executable,
    args,
    cwd: path.dirname(executable),
    env: makeElectronEnvironment(),
    timeout: 90000,
    acceptDownloads: false,
  })
}

function spawnDuplicateDesktop(executable, userDataDir, configPath = null) {
  const args = ['--trip-user-data-dir', path.resolve(userDataDir)]
  if (configPath) args.push('--trip-config', path.resolve(configPath))
  return childProcess.spawn(executable, args, {
    cwd: path.dirname(executable),
    env: makeElectronEnvironment(),
    shell: false,
    windowsHide: true,
    stdio: 'ignore',
  })
}

function waitForProcessClose(child, timeout = 20000) {
  return new Promise((resolve, reject) => {
    let settled = false
    const finish = (callback, value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      callback(value)
    }
    const timer = setTimeout(() => finish(reject, Object.assign(new Error(), { code: 'duplicate_process_timeout' })), timeout)
    child.once('error', () => finish(reject, Object.assign(new Error(), { code: 'duplicate_process_spawn_failed' })))
    child.once('close', (code, signal) => finish(resolve, { code, signal }))
    if (child.exitCode !== null || child.signalCode !== null) {
      queueMicrotask(() => finish(resolve, { code: child.exitCode, signal: child.signalCode }))
    }
  })
}

async function waitForManagerState(page, expectedPhases = ['ready', 'error'], timeout = 60000, screenshotName = 'manager-state-timeout.png') {
  await page.locator('#status-dot').waitFor({ state: 'attached', timeout: 15000 })
  try {
    await page.waitForFunction(
      (phases) => phases.includes(document.getElementById('status-dot')?.dataset.phase),
      expectedPhases,
      { timeout },
    )
  } catch {
    await saveScreenshot(page, screenshotName)
    throw Object.assign(new Error(), { code: 'manager_state_timeout' })
  }
  const status = await page.evaluate(() => window.tripDesktop.getStatus())
  return {
    phase: status.phase,
    stage: status.stage,
    errorCode: status.errorCode,
    host: status.host,
    port: status.port,
    origin: status.origin,
    dataDir: status.dataDir,
    frontendDist: status.frontendDist,
    configExists: status.configExists,
    llmConfigured: status.llmConfigured,
    amapConfigured: status.amapConfigured,
    mobileEnabled: status.mobileEnabled,
    workerEnabled: status.workerEnabled,
  }
}

async function saveScreenshot(page, filename) {
  if (!page || page.isClosed()) return null
  const screenshotPath = path.join(EVIDENCE_DIR, filename)
  try {
    await page.screenshot({ path: screenshotPath, fullPage: true, timeout: 10000 })
    evidence.screenshots.push(path.resolve(screenshotPath))
    return screenshotPath
  } catch {
    return null
  }
}

async function capturePackagedSetupFailure(managerPage, {
  configPath, dataDir, databasePath, fakeProvider,
}) {
  const diagnostic = {
    temporaryConfigurationExists: Boolean(configPath && fs.existsSync(configPath)),
    temporaryDataDirectoryExists: Boolean(dataDir && fs.existsSync(dataDir)),
    temporaryDatabaseExists: Boolean(databasePath && fs.existsSync(databasePath)),
    fakeProviderRequests: fakeProvider ? fakeProvider.requestCount : null,
    managerPageOpen: Boolean(managerPage && !managerPage.isClosed()),
  }
  if (!diagnostic.managerPageOpen) return diagnostic

  diagnostic.screenshotCaptured = Boolean(await saveScreenshot(managerPage, 'packaged-first-setup-failure.png'))
  try {
    diagnostic.safeDom = await managerPage.evaluate(() => {
      const text = (id) => {
        const value = document.getElementById(id)?.textContent
        return typeof value === 'string' ? value.trim().slice(0, 500) : null
      }
      const badge = document.getElementById('configuration-badge')
      const phase = document.getElementById('status-dot')?.dataset?.phase
      return {
        profileState: typeof badge?.dataset?.state === 'string' ? badge.dataset.state : null,
        configurationBadge: text('configuration-badge'),
        configurationMessage: text('configuration-message'),
        configurationWarning: text('configuration-warning'),
        servicePhase: typeof phase === 'string' ? phase : null,
        serviceTitle: text('status-title'),
        serviceMessage: text('status-message'),
        saveDisabled: document.getElementById('save-configuration')?.disabled === true,
        discardDisabled: document.getElementById('discard-configuration')?.disabled === true,
        fieldsetsDisabled: Array.from(
          document.querySelectorAll('#configuration-form fieldset'),
          (fieldset) => fieldset.disabled === true,
        ),
      }
    })
  } catch {
    diagnostic.safeDomUnavailable = true
  }
  try {
    diagnostic.safeServiceStatus = await managerPage.evaluate(async () => {
      const status = await window.tripDesktop.getStatus()
      const errorCode = typeof status?.errorCode === 'string' && /^[a-z0-9_]{1,64}$/.test(status.errorCode)
        ? status.errorCode
        : null
      return {
        phase: typeof status?.phase === 'string' ? status.phase : null,
        errorCode,
        port: Number.isInteger(status?.port) ? status.port : null,
        llmConfigured: typeof status?.llmConfigured === 'boolean' ? status.llmConfigured : null,
        amapConfigured: typeof status?.amapConfigured === 'boolean' ? status.amapConfigured : null,
        mobileEnabled: typeof status?.mobileEnabled === 'boolean' ? status.mobileEnabled : null,
        workerEnabled: typeof status?.workerEnabled === 'boolean' ? status.workerEnabled : null,
      }
    })
  } catch {
    diagnostic.safeServiceStatusUnavailable = true
  }
  return diagnostic
}

function waitForAppClose(app, timeout = 30000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(Object.assign(new Error(), { code: 'electron_exit_timeout' })), timeout)
    app.once('close', () => {
      clearTimeout(timer)
      resolve()
    })
  })
}

async function closeAppGracefully(app, managerPage) {
  if (!app) return
  try {
    const closed = waitForAppClose(app)
    if (managerPage && !managerPage.isClosed()) {
      const exit = managerPage.getByRole('button', { name: '退出并停止服务' })
      if (await exit.count()) await exit.click({ timeout: 4000 })
    }
    await closed
  } catch {
    try { await app.close() } catch {}
  }
}

function getHealth(origin, timeout = 1500) {
  return new Promise((resolve, reject) => {
    const request = http.get(`${origin}/health`, { timeout }, (response) => {
      const chunks = []
      response.on('data', (chunk) => chunks.push(chunk))
      response.on('end', () => {
        try { resolve({ statusCode: response.statusCode, body: JSON.parse(Buffer.concat(chunks).toString('utf8')) }) }
        catch { reject(Object.assign(new Error(), { code: 'health_invalid_json' })) }
      })
    })
    request.once('timeout', () => request.destroy(Object.assign(new Error(), { code: 'health_timeout' })))
    request.once('error', () => reject(Object.assign(new Error(), { code: 'health_unreachable' })))
  })
}

function assertPackagedHealthCapabilities(health, { screenshotFeatures }) {
  assert.equal(health.statusCode, 200)
  assert.equal(health.body.status, 'healthy')
  assert.deepEqual(Object.keys(health.body.capabilities).sort(), PUBLIC_HEALTH_CAPABILITIES.slice().sort())
  const capabilities = health.body.capabilities
  assert.equal(capabilities.trip_plan_async, true)
  assert.equal(capabilities.audit_enabled, true)
  assert.equal(capabilities.restaurant_enabled, true)
  assert.equal(capabilities.readiness_enabled, true)
  assert.equal(capabilities.ticket_enabled, true)
  assert.equal(capabilities.hotel_thin_flow_enabled, screenshotFeatures)
}

async function startFakeModelProvider() {
  let requestCount = 0
  const server = http.createServer((_request, response) => {
    requestCount += 1
    response.writeHead(503, { 'content-type': 'application/json' })
    response.end('{"error":"packaged QA fake endpoint; no provider use expected"}')
  })
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  const address = server.address()
  assert.ok(address && typeof address === 'object')
  return {
    server,
    origin: `http://127.0.0.1:${address.port}/v1`,
    get requestCount() { return requestCount },
  }
}

function localPythonRuntime() {
  return resolveQaPythonRuntime(REPOSITORY_ROOT)
}

function makeQaPythonEnvironment() {
  if (!QA_ENV_ROOT) {
    throw Object.assign(new Error(), { code: 'qa_fixture_root_invalid' })
  }
  return createQaPythonEnvironment(REPOSITORY_ROOT, QA_ENV_ROOT, { source: process.env })
}

function runQaPython(args) {
  const python = localPythonRuntime()
  return runQaPythonProcess(python, args, {
    cwd: path.join(REPOSITORY_ROOT, 'backend'),
    env: makeQaPythonEnvironment(),
    timeout: 60000,
  })
}

function runQaFixture(command, args) {
  const script = path.join(DESKTOP_ROOT, 'scripts', 'seed-packaged-qa.py')
  return parseQaFixtureResult(runQaPython([script, command, ...args]))
}

function runBackupTool(args) {
  const script = path.join(REPOSITORY_ROOT, 'backend', 'scripts', 'backup_project.py')
  requireQaPythonSuccess(runQaPython([script, ...args]))
}

function waitForNewWindow(app, timeout = 20000) {
  return new Promise((resolve, reject) => {
    const onWindow = (page) => {
      clearTimeout(timer)
      resolve(page)
    }
    const timer = setTimeout(() => {
      app.removeListener('window', onWindow)
      reject(Object.assign(new Error(), { code: 'business_window_timeout' }))
    }, timeout)
    app.once('window', onWindow)
  })
}

async function verifyBusinessSession(page, stage) {
  evidence.currentStage = `${stage}_session_check`
  const session = await page.evaluate(async () => {
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 10000)
    try {
      const response = await fetch('/api/auth/session', {
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { 'Cache-Control': 'no-store' },
        signal: controller.signal,
      })
      const body = await response.json().catch(() => null)
      return { status: response.status, authenticated: body?.authenticated === true }
    } finally {
      clearTimeout(timer)
    }
  })
  assert.equal(session.status, 200)
  assert.equal(session.authenticated, true)
}

async function waitForPackagedBusinessWindow(app, managerPage, {
  expectedOrigin = null,
  openWorkspace = true,
  screenshotName = 'packaged-workbench-home.png',
  stage = 'business_window',
} = {}) {
  const opened = waitForNewWindow(app)
  if (openWorkspace) {
    evidence.currentStage = `${stage}_open_workspace`
    await managerPage.getByRole('button', { name: '打开规划工作台' }).click()
  }
  evidence.currentStage = `${stage}_window_open`
  const page = await opened
  return verifyPackagedBusinessPage(page, { expectedOrigin, screenshotName, stage })
}

async function verifyPackagedBusinessPage(page, {
  expectedOrigin = null,
  screenshotName = 'packaged-workbench-home.png',
  stage = 'business_window',
} = {}) {
  await page.waitForLoadState('domcontentloaded', { timeout: 20000 })
  const origin = new URL(page.url()).origin
  if (expectedOrigin) assert.equal(origin, expectedOrigin)
  assert.equal(await page.evaluate(() => typeof window.tripDesktop), 'undefined')
  evidence.currentStage = `${stage}_login_or_home`
  await page.waitForFunction(
    () => {
      const loginReady = location.pathname === '/login'
        && document.querySelector('.login-title')?.textContent?.trim() === '访问旅行助手'
      const homeReady = location.pathname === '/'
        && document.querySelector('.form-intro p')?.textContent?.trim() === '新建旅程'
      return loginReady || homeReady
    },
    null,
    { timeout: 20000 },
  )
  const authMode = await page.evaluate(() => {
    if (location.pathname === '/login'
      && document.querySelector('.login-title')?.textContent?.trim() === '访问旅行助手') return 'fresh_login'
    if (location.pathname === '/'
      && document.querySelector('.form-intro p')?.textContent?.trim() === '新建旅程') return 'session_reused'
    return 'unready'
  })
  assert.ok(authMode === 'fresh_login' || authMode === 'session_reused')
  if (authMode === 'fresh_login') {
    await saveScreenshot(page, `${stage}-login.png`)
    evidence.currentStage = `${stage}_login_heading`
    await page.getByRole('heading', { name: '访问旅行助手' }).waitFor({ timeout: 10000 })
    await page.locator('input[type="password"]').fill(FIXTURE_PASSWORD)
    const submit = page.locator('form button[type="submit"]').first()
    assert.equal(await submit.count(), 1)
    evidence.currentStage = `${stage}_login_submit`
    await submit.click()
  }
  evidence.currentStage = `${stage}_home_ready`
  await page.getByText('新建旅程', { exact: true }).waitFor({ state: 'visible', timeout: 20000 })
  assert.equal(new URL(page.url()).origin, origin)
  assert.equal(new URL(page.url()).pathname, '/')
  assert.equal(await page.evaluate(() => typeof window.tripDesktop), 'undefined')
  await verifyBusinessSession(page, stage)
  assert.ok((await page.context().cookies(origin)).some((cookie) => cookie.name === 'trip_session' && cookie.httpOnly))
  await saveScreenshot(page, screenshotName)
  return { page, origin, authMode }
}

async function verifyBusinessData(page, fixture) {
  const result = await page.evaluate(async ({ tripId, textItemId, imageItemId }) => {
    const tripResponse = await fetch(`/api/trips/${tripId}`)
    const tripBody = await tripResponse.json()
    const textResponse = await fetch(`/api/knowledge/items/${textItemId}`)
    const textBody = await textResponse.json()
    const imageResponse = await fetch(`/api/knowledge/items/${imageItemId}`)
    const imageBody = await imageResponse.json()
    const assetUrl = imageBody.assets?.[0]?.url
    if (!assetUrl) return { tripStatus: tripResponse.status, textStatus: textResponse.status, imageStatus: imageResponse.status, imageBytes: [] }
    const assetResponse = await fetch(assetUrl)
    return {
      tripStatus: tripResponse.status,
      tripCity: tripBody.data?.city,
      textStatus: textResponse.status,
      textPresent: textBody.item?.original_text === 'D1 packaged upgrade fixture: West Lake evening walk',
      imageStatus: imageResponse.status,
      assetStatus: assetResponse.status,
      imageBytes: Array.from(new Uint8Array(await assetResponse.arrayBuffer())),
    }
  }, {
    tripId: fixture.trip_id,
    textItemId: fixture.text_item_id,
    imageItemId: fixture.image_item_id,
  })
  assert.equal(result.tripStatus, 200)
  assert.equal(result.tripCity, '杭州')
  assert.equal(result.textStatus, 200)
  assert.equal(result.textPresent, true)
  assert.equal(result.imageStatus, 200)
  assert.equal(result.assetStatus, 200)
  const imageHash = crypto.createHash('sha256').update(Buffer.from(result.imageBytes)).digest('hex')
  assert.equal(imageHash, fixture.image_sha256)
  return { tripReadable: true, textReadable: true, originalImageSha256Matches: true }
}

async function runMissingConfiguration(installDir) {
  evidence.currentStage = 'fresh_profile_default_state'
  const testRoot = path.resolve(evidence._testRoot)
  const userDataDir = path.join(testRoot, '缺配置 userData')
  const dataDir = path.join(userDataDir, 'data')
  const configPath = defaultUserDataConfig(userDataDir)
  const executable = path.join(installDir, '行旅计划.exe')
  let app = null
  let page = null
  try {
    app = await launchDesktop(executable, userDataDir)
    page = await app.firstWindow()
    const status = await waitForManagerState(page, ['idle'])
    assert.equal(status.phase, 'idle')
    await page.waitForFunction(
      () => document.getElementById('configuration-badge')?.dataset.state === 'fresh',
      null,
      { timeout: 20000 },
    )
    const profile = await page.evaluate(() => window.tripDesktop.readConfiguration().then((result) => ({
      ok: result.ok,
      state: result.state,
      setup_available: result.setup_available,
    })))
    assert.equal(profile.ok, true)
    assert.equal(profile.state, 'fresh')
    assert.equal(profile.setup_available, true)
    assert.equal(await page.locator('#save-configuration').isDisabled(), false)
    assert.equal(await page.locator('#save-configuration').textContent(), '创建本机资料并保存')
    assert.equal(fs.existsSync(configPath), false)
    assert.equal(fs.existsSync(dataDir), false)
    assert.equal(fs.existsSync(path.join(dataDir, 'trip_planner.sqlite3')), false)
    assertPackagedBackendChildCounts(await waitForRuntimePid(app), installDir, { serve: 0, control: 0, inspect: 0, other: 0 }, 'fresh_profile_before_explicit_setup')
    await saveScreenshot(page, 'packaged-fresh-profile-setup-available.png')
    record({
      case: 'fresh_profile_setup_available',
      outcome: 'passed',
      profileState: profile.state,
      setupAvailable: profile.setup_available,
      backendSpawned: false,
      configCreatedBeforeConsent: false,
      databaseCreatedBeforeConsent: false,
    })
    await closeAppGracefully(app, page)
    app = null
  } finally {
    await closeAppGracefully(app, page)
    fs.rmSync(userDataDir, { recursive: true, force: true })
  }
}

async function runMissingDatabase(installDir) {
  evidence.currentStage = 'missing_database'
  const testRoot = path.resolve(evidence._testRoot)
  const userDataDir = path.join(testRoot, '缺数据库 userData')
  const dataDir = path.join(testRoot, '缺数据库 data')
  fs.mkdirSync(dataDir, { recursive: true })
  const port = await freeLoopbackPort()
  assert.notEqual(port, 8000)
  const configPath = writeConfig(userDataDir, dataDir, port)
  const app = await launchDesktop(path.join(installDir, '行旅计划.exe'), userDataDir)
  let page = null
  try {
    page = await app.firstWindow()
    const status = await waitForManagerState(page, ['error'])
    assert.equal(status.errorCode, 'profile_incomplete')
    assert.equal(fs.existsSync(path.join(dataDir, 'trip_planner.sqlite3')), false)
    const profile = await page.evaluate(() => window.tripDesktop.readConfiguration().then((result) => ({
      ok: result.ok,
      state: result.state,
      setup_available: result.setup_available,
    })))
    assert.equal(profile.ok, true)
    assert.equal(profile.state, 'profile_incomplete')
    assert.equal(profile.setup_available, false)
    assert.equal(await page.locator('#save-configuration').textContent(), '校验并保存（不调用 API）')
    assert.equal(fs.existsSync(path.join(dataDir, 'trip_planner.sqlite3')), false)
    assertPackagedBackendChildCounts(await waitForRuntimePid(app), installDir, { serve: 0, control: 0, inspect: 0, other: 0 }, 'missing_database_existing_profile')
    await saveScreenshot(page, 'packaged-missing-database.png')
    record({
      case: 'missing_database',
      outcome: 'passed',
      code: status.errorCode,
      profileState: profile.state,
      setupAvailable: profile.setup_available,
      inspectMayHaveRun: true,
      serveSpawned: false,
      databaseCreated: false,
    })
  } finally {
    await closeAppGracefully(app, page)
    fs.rmSync(userDataDir, { recursive: true, force: true })
    fs.rmSync(dataDir, { recursive: true, force: true })
  }
}

async function runPackagedFirstSetupSaveAndColdRestart(installDir, testRoot, coldInstallDir) {
  const fakeProvider = await startFakeModelProvider()
  const userDataDir = path.join(testRoot, '默认首次配置 userData')
  const configPath = defaultUserDataConfig(userDataDir)
  const dataDir = path.join(userDataDir, 'data')
  const databasePath = path.join(dataDir, 'trip_planner.sqlite3')
  const setupPort = await freeLoopbackPort()
  assert.notEqual(setupPort, 8000)
  assert.notEqual(setupPort, Number(new URL(fakeProvider.origin).port))

  let setupApp = null
  let setupManager = null
  let setupBusinessPage = null
  let setupParentPid = null
  let setupServePid = null
  let existingApp = null
  let existingManager = null
  let existingBusinessPage = null
  let existingParentPid = null
  let existingServePid = null
  let coldApp = null
  let coldManager = null
  let coldBusinessPage = null
  let coldParentPid = null
  let coldServePid = null
  let diagnosticManager = null

  try {
    assert.equal(fs.existsSync(configPath), false)
    assert.equal(fs.existsSync(dataDir), false)
    assert.equal(fs.existsSync(databasePath), false)

    evidence.currentStage = 'packaged_setup_fresh_launch'
    setupApp = await launchDesktop(path.join(installDir, '行旅计划.exe'), userDataDir)
    setupManager = await setupApp.firstWindow()
    diagnosticManager = setupManager
    evidence.currentStage = 'packaged_setup_fresh_manager_ready'
    await setupManager.getByRole('heading', { name: '行旅计划' }).waitFor({ timeout: 15000 })
    const idleStatus = await waitForManagerState(setupManager, ['idle'], 30000, 'packaged-setup-fresh-idle-timeout.png')
    assert.equal(idleStatus.phase, 'idle')
    await setupManager.waitForFunction(
      () => document.getElementById('configuration-badge')?.dataset.state === 'fresh',
      null,
      { timeout: 20000 },
    )
    const freshProfile = await setupManager.evaluate(() => window.tripDesktop.readConfiguration().then((result) => ({
      ok: result.ok,
      state: result.state,
      setup_available: result.setup_available,
    })))
    assert.equal(freshProfile.ok, true)
    assert.equal(freshProfile.state, 'fresh')
    assert.equal(freshProfile.setup_available, true)
    assert.equal(await setupManager.locator('#save-configuration').isDisabled(), false)
    assert.equal(await setupManager.locator('#save-configuration').textContent(), '创建本机资料并保存')
    assert.equal(fs.existsSync(configPath), false)
    assert.equal(fs.existsSync(dataDir), false)
    assert.equal(fs.existsSync(databasePath), false)
    setupParentPid = await waitForRuntimePid(setupApp)
    assertPackagedBackendChildCounts(
      setupParentPid, installDir, { serve: 0, control: 0, inspect: 0, other: 0 }, 'packaged_setup_fresh_before_consent',
    )
    await saveScreenshot(setupManager, 'packaged-first-setup-fresh-profile.png')

    await setupManager.locator('#service-port').fill(String(setupPort))
    await setupManager.locator('#llm-base-url').fill(fakeProvider.origin)
    await setupManager.locator('#llm-model-id').fill('packaged-planner-v1')
    await setupManager.locator('#llm-api-key').fill(SETUP_LLM_KEY)
    await setupManager.locator('#amap-api-key').fill(SETUP_AMAP_KEY)
    await setupManager.locator('#app-access-password').fill(FIXTURE_PASSWORD)
    const setupBusinessPromise = waitForNewWindow(setupApp).then(
      (page) => ({ page }),
      (error) => ({ error }),
    )
    evidence.currentStage = 'packaged_setup_explicit_create_click'
    await setupManager.locator('#save-configuration').click()
    evidence.currentStage = 'packaged_setup_backend_ready'
    const setupStatus = await waitForManagerState(setupManager, ['ready'], 60000, 'packaged-setup-ready-timeout.png')
    assert.equal(setupStatus.phase, 'ready')
    assert.equal(setupStatus.port, setupPort)
    assert.equal(setupStatus.workerEnabled, true)
    assert.equal(path.resolve(setupStatus.dataDir), path.resolve(dataDir))
    evidence.currentStage = 'packaged_setup_ui_confirmed'
    await setupManager.waitForFunction(
      () => document.getElementById('configuration-message')?.textContent.includes('本机资料已创建并校验'),
      null,
      { timeout: 20000 },
    )
    assert.equal(fs.existsSync(configPath), true)
    assert.equal(fs.existsSync(dataDir), true)
    assert.equal(fs.existsSync(databasePath), true)
    assert.equal(path.resolve(configPath), path.resolve(userDataDir, 'config', 'desktop.env'))
    assert.equal(path.resolve(dataDir), path.resolve(userDataDir, 'data'))
    assertStoredFrontendPath(configPath, path.join(installDir, 'resources', 'frontend-dist'))
    const initialConfiguration = await setupManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(initialConfiguration.ok, true)
    assert.equal(initialConfiguration.state, 'ready')
    assert.equal(initialConfiguration.configuration.values.port, setupPort)
    assert.equal(initialConfiguration.configuration.values.llm_model_id, 'packaged-planner-v1')
    assert.equal(initialConfiguration.configuration.secret_present.llm_api_key, true)
    assert.equal(initialConfiguration.configuration.secret_present.amap_api_key, true)
    assert.equal(JSON.stringify(initialConfiguration).includes(SETUP_LLM_KEY), false)
    assert.equal(JSON.stringify(initialConfiguration).includes(SETUP_AMAP_KEY), false)
    assertPackagedHealthCapabilities(await getHealth(setupStatus.origin), { screenshotFeatures: false })
    assert.equal(fakeProvider.requestCount, 0)
    const setupChildren = serviceChildren(setupParentPid, installDir)
    assert.equal(setupChildren.length, 1)
    setupServePid = Number(setupChildren[0].pid)
    assertPackagedBackendChildCounts(
      setupParentPid, installDir, { serve: 1, control: 0, inspect: 0, other: 0 }, 'packaged_setup_first_profile_ready',
    )
    const setupBusinessResult = await setupBusinessPromise
    if (setupBusinessResult.error) throw setupBusinessResult.error
    setupBusinessPage = setupBusinessResult.page
    const firstBusiness = await verifyPackagedBusinessPage(setupBusinessPage, {
      expectedOrigin: setupStatus.origin,
      stage: 'packaged_setup_first_business',
      screenshotName: 'packaged-first-setup-first-login-home.png',
    })
    assert.equal(firstBusiness.authMode, 'fresh_login')
    assert.equal(await setupManager.locator('#discard-configuration').isDisabled(), true)
    await saveScreenshot(setupManager, 'packaged-first-setup-ready-manager.png')
    await exitPackagedManagerNormally(setupApp, setupManager, {
      origin: setupStatus.origin,
      port: setupPort,
      servePid: setupServePid,
      parentPid: setupParentPid,
      installRoot: installDir,
      stage: 'packaged_setup_first_profile',
    })
    setupApp = null
    setupManager = null
    setupBusinessPage = null

    evidence.currentStage = 'packaged_setup_offline_seed'
    const seeded = runQaFixture('seed', ['--data-dir', path.resolve(dataDir)])
    assert.equal(seeded.integrity, 'ok')
    assert.equal(seeded.foreign_key_violations, 0)
    assert.equal(seeded.active_job_count, 0)
    assert.deepEqual(seeded.jobs, EXPECTED_FIXTURE_JOBS)
    const fixtureBaseline = inspectQaFixture(dataDir, seeded)
    assertFixtureDomainPreserved(fixtureBaseline, seeded)

    const nextPort = await freeLoopbackPort()
    assert.notEqual(nextPort, 8000)
    assert.notEqual(nextPort, setupPort)
    assert.notEqual(nextPort, Number(new URL(fakeProvider.origin).port))
    evidence.currentStage = 'packaged_setup_existing_profile_launch'
    existingApp = await launchDesktop(path.join(installDir, '行旅计划.exe'), userDataDir)
    existingManager = await existingApp.firstWindow()
    diagnosticManager = existingManager
    evidence.currentStage = 'packaged_setup_existing_profile_ready'
    const existingStatus = await waitForManagerState(existingManager, ['ready'], 60000, 'packaged-setup-existing-timeout.png')
    assert.equal(existingStatus.port, setupPort)
    assert.equal(existingStatus.workerEnabled, true)
    assertPackagedHealthCapabilities(await getHealth(existingStatus.origin), { screenshotFeatures: false })
    const existingConfiguration = await existingManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(existingConfiguration.ok, true)
    assert.equal(existingConfiguration.state, 'ready')
    assert.equal(existingConfiguration.configuration.values.port, setupPort)
    assert.equal(existingConfiguration.configuration.values.llm_model_id, 'packaged-planner-v1')
    assert.equal(await existingManager.locator('#discard-configuration').isDisabled(), true)
    existingParentPid = await waitForRuntimePid(existingApp)
    existingServePid = Number(serviceChildren(existingParentPid, installDir)[0]?.pid)
    assert.ok(existingServePid > 0)
    assertPackagedBackendChildCounts(
      existingParentPid, installDir, { serve: 1, control: 0, inspect: 0, other: 0 }, 'packaged_setup_existing_profile_ready',
    )
    const existingBusiness = await waitForPackagedBusinessWindow(existingApp, existingManager, {
      expectedOrigin: existingStatus.origin,
      screenshotName: 'packaged-existing-profile-session-reused-home.png',
      stage: 'packaged_setup_existing_profile_business',
    })
    existingBusinessPage = existingBusiness.page
    assert.equal(existingBusiness.authMode, 'session_reused')

    const nextOcrModel = 'packaged-ocr-v2'
    const nextExtractionModel = 'packaged-extractor-v2'
    await existingManager.locator('#service-port').fill(String(nextPort))
    await existingManager.locator('#llm-model-id').fill('packaged-planner-v2')
    await existingManager.locator('#llm-api-key').fill(ROTATED_LLM_KEY)
    await existingManager.locator('#extraction-base-url').fill(fakeProvider.origin)
    await existingManager.locator('#extraction-model-id').fill(nextExtractionModel)
    await existingManager.locator('#extraction-api-key').fill(SETUP_EXTRACTION_KEY)
    await existingManager.locator('#ocr-base-url').fill(fakeProvider.origin)
    await existingManager.locator('#ocr-model-id').fill(nextOcrModel)
    await existingManager.locator('#ocr-api-key').fill(SETUP_OCR_KEY)
    evidence.currentStage = 'packaged_setup_screenshot_features_enable'
    assert.equal(await existingManager.locator('#enable-screenshot-features').isEnabled(), true)
    await existingManager.locator('#enable-screenshot-features').check()
    evidence.currentStage = 'packaged_setup_existing_profile_save'
    await existingManager.locator('#save-configuration').click()
    await existingManager.waitForFunction(
      () => document.getElementById('configuration-message')?.textContent.includes('下次启动生效'),
      null,
      { timeout: 30000 },
    )
    const savedConfiguration = await existingManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(savedConfiguration.ok, true)
    assert.equal(savedConfiguration.state, 'ready')
    assert.equal(savedConfiguration.configuration.values.port, nextPort)
    assert.equal(savedConfiguration.configuration.values.llm_model_id, 'packaged-planner-v2')
    assertStoredFrontendPath(configPath, path.join(installDir, 'resources', 'frontend-dist'))
    for (const secretField of ['llm_api_key', 'amap_api_key', 'extraction_api_key', 'ocr_api_key']) {
      assert.equal(savedConfiguration.configuration.secret_present[secretField], true)
    }
    for (const capability of [
      'knowledge_worker_enabled',
      'knowledge_image_upload_enabled',
      'hotel_enabled',
      'hotel_image_upload_enabled',
      'hotel_list_enabled',
      'hotel_thin_flow_enabled',
    ]) {
      assert.equal(savedConfiguration.configuration.capabilities[capability], true, `saved configuration must enable ${capability}`)
    }
    for (const secret of [SETUP_LLM_KEY, SETUP_AMAP_KEY, ROTATED_LLM_KEY, SETUP_EXTRACTION_KEY, SETUP_OCR_KEY]) {
      assert.equal(JSON.stringify(savedConfiguration).includes(secret), false)
    }
    assert.equal(await existingManager.locator('#enable-screenshot-features').isChecked(), false)
    assert.equal(await existingManager.locator('#discard-configuration').isDisabled(), true)
    assert.equal((await existingManager.evaluate(() => window.tripDesktop.getStatus())).port, setupPort)
    assertPackagedHealthCapabilities(await getHealth(existingStatus.origin), { screenshotFeatures: false })
    assert.equal(await portConnects(nextPort), false)
    assert.equal(fakeProvider.requestCount, 0)
    assertPackagedBackendChildCounts(
      existingParentPid, installDir, { serve: 1, control: 0, inspect: 0, other: 0 }, 'packaged_setup_saved_old_service_still_running',
    )
    const persistedBeforeColdRestart = inspectQaFixture(dataDir, fixtureBaseline)
    assertFixtureDomainPreserved(persistedBeforeColdRestart, fixtureBaseline)
    assert.equal(persistedBeforeColdRestart.session_rows, fixtureBaseline.session_rows)
    await saveScreenshot(existingManager, 'packaged-existing-profile-saved-next-start.png')
    await exitPackagedManagerNormally(existingApp, existingManager, {
      origin: existingStatus.origin,
      port: setupPort,
      servePid: existingServePid,
      parentPid: existingParentPid,
      installRoot: installDir,
      stage: 'packaged_setup_existing_profile',
    })
    existingApp = null
    existingManager = null
    existingBusinessPage = null

    const configHashBeforeColdRestart = digest(configPath)
    evidence.currentStage = 'packaged_setup_cold_restart_launch'
    coldApp = await launchDesktop(path.join(coldInstallDir, '行旅计划.exe'), userDataDir)
    coldManager = await coldApp.firstWindow()
    diagnosticManager = coldManager
    evidence.currentStage = 'packaged_setup_cold_restart_ready'
    const coldStatus = await waitForManagerState(coldManager, ['ready'], 60000, 'packaged-setup-cold-restart-timeout.png')
    assert.equal(coldStatus.port, nextPort)
    assert.equal(await portConnects(setupPort), false)
    assert.equal(coldStatus.workerEnabled, true)
    assert.equal(path.resolve(coldStatus.dataDir), path.resolve(dataDir))
    assert.equal(
      path.resolve(coldStatus.frontendDist),
      path.resolve(coldInstallDir, 'resources', 'frontend-dist'),
    )
    assertStoredFrontendPath(configPath, path.join(installDir, 'resources', 'frontend-dist'))
    assertPackagedHealthCapabilities(await getHealth(coldStatus.origin), { screenshotFeatures: true })
    const coldConfiguration = await coldManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(coldConfiguration.ok, true)
    assert.equal(coldConfiguration.state, 'ready')
    assert.equal(coldConfiguration.configuration.values.port, nextPort)
    assert.equal(coldConfiguration.configuration.values.llm_model_id, 'packaged-planner-v2')
    assert.equal(digest(configPath), configHashBeforeColdRestart)
    assert.equal(coldConfiguration.configuration.secret_present.llm_api_key, true)
    for (const capability of [
      'knowledge_worker_enabled',
      'knowledge_image_upload_enabled',
      'hotel_enabled',
      'hotel_image_upload_enabled',
      'hotel_list_enabled',
      'hotel_thin_flow_enabled',
    ]) {
      assert.equal(coldConfiguration.configuration.capabilities[capability], true, `cold configuration must enable ${capability}`)
    }
    assert.equal(await coldManager.locator('#discard-configuration').isDisabled(), true)
    coldParentPid = await waitForRuntimePid(coldApp)
    coldServePid = Number(serviceChildren(coldParentPid, coldInstallDir)[0]?.pid)
    assert.ok(coldServePid > 0)
    assertPackagedBackendChildCounts(
      coldParentPid, coldInstallDir, { serve: 1, control: 0, inspect: 0, other: 0 }, 'packaged_setup_cold_restart_ready',
    )
    const coldBusiness = await waitForPackagedBusinessWindow(coldApp, coldManager, {
      expectedOrigin: coldStatus.origin,
      screenshotName: 'packaged-cold-restart-session-reused-home.png',
      stage: 'packaged_setup_cold_restart_business',
    })
    coldBusinessPage = coldBusiness.page
    assert.equal(coldBusiness.authMode, 'session_reused')
    const persistedAfterColdRestart = inspectQaFixture(dataDir, fixtureBaseline)
    assertFixtureDomainPreserved(persistedAfterColdRestart, fixtureBaseline)
    assert.equal(persistedAfterColdRestart.session_rows, fixtureBaseline.session_rows)
    assert.deepEqual(await verifyBusinessData(coldBusinessPage, fixtureBaseline), {
      tripReadable: true,
      textReadable: true,
      originalImageSha256Matches: true,
    })
    assert.equal(fakeProvider.requestCount, 0)
    await saveScreenshot(coldManager, 'packaged-first-setup-cold-restart-ready.png')
    await exitPackagedManagerNormally(coldApp, coldManager, {
      origin: coldStatus.origin,
      port: nextPort,
      servePid: coldServePid,
      parentPid: coldParentPid,
      installRoot: coldInstallDir,
      stage: 'packaged_setup_cold_restart',
    })
    assert.equal(digest(configPath), configHashBeforeColdRestart)
    coldApp = null
    coldManager = null
    coldBusinessPage = null
    record({
      case: 'packaged_first_setup_save_and_cold_restart',
      outcome: 'passed',
      configCreatedAtDefaultUserDataPath: true,
      actualDatabaseCreated: true,
      minimalWorkerAndCoreHealth: true,
      fullScreenshotFeaturesEnabled: true,
      activeBackendKeptOldPortUntilNormalExit: true,
      coldRestartUsedDirectoryB: true,
      configShaUnchangedAcrossColdRestart: true,
      coldRestartLoadedNewPort: coldStatus.port === nextPort,
      businessAuthModes: ['fresh_login', existingBusiness.authMode, coldBusiness.authMode],
      sessionEndpointVerified: true,
      sampleTripImageAndIdentityPreserved: true,
      cancelledSampleJobsRetained: true,
      fakeProviderConfigured: true,
      fakeProviderRequests: fakeProvider.requestCount,
      realProviderConfigured: false,
      ownedServeControlInspectHelpersExited: true,
    })
  } catch (error) {
    evidence.diagnostics.packagedFirstSetupFailure = {
      stage: evidence.currentStage,
      ...await capturePackagedSetupFailure(diagnosticManager, { configPath, dataDir, databasePath, fakeProvider }),
    }
    throw error
  } finally {
    await closeAppGracefully(setupApp, setupManager)
    await closeAppGracefully(existingApp, existingManager)
    await closeAppGracefully(coldApp, coldManager)
    if (setupServePid) await waitForServiceGone(setupServePid, installDir).catch(() => {})
    if (existingServePid) await waitForServiceGone(existingServePid, installDir).catch(() => {})
    if (coldServePid) await waitForServiceGone(coldServePid, coldInstallDir).catch(() => {})
    if (setupParentPid) await waitForPackagedBackendChildrenGone(setupParentPid, installDir).catch(() => {})
    if (existingParentPid) await waitForPackagedBackendChildrenGone(existingParentPid, installDir).catch(() => {})
    if (coldParentPid) await waitForPackagedBackendChildrenGone(coldParentPid, coldInstallDir).catch(() => {})
    if (fakeProvider.server.listening) await new Promise((resolve) => fakeProvider.server.close(resolve))
  }
}

function record(result) {
  evidence.results.push(Object.freeze(result))
}

async function waitForRuntimePid(app) {
  return Number(await app.evaluate(() => process.pid))
}

async function runOwnedReadyAndDuplicate(installDir, userDataDir, dataDir, configPath, databasePath, port, fixture = null) {
  evidence.currentStage = 'owned_service_start'
  assert.notEqual(port, 8000)
  const configuredPort = Number(fs.readFileSync(configPath, 'utf8').match(/^PORT=(\d+)$/m)?.[1])
  assert.equal(configuredPort, port, 'the caller-owned config must stay fixed during the launch scenario')
  const configHash = digest(configPath)
  let app = null
  let managerPage = null
  let origin = null
  let childPid = null
  let authMode = null
  try {
    app = await launchDesktop(path.join(installDir, '行旅计划.exe'), userDataDir)
    managerPage = await app.firstWindow()
    await managerPage.getByRole('heading', { name: '行旅计划' }).waitFor()
    const status = await waitForManagerState(managerPage, ['ready'])
    assert.equal(status.phase, 'ready')
    assert.equal(status.port, port)
    assert.equal(status.llmConfigured, false)
    assert.equal(status.amapConfigured, false)
    assert.equal(status.workerEnabled, false)
    origin = status.origin
    assert.equal(path.resolve(status.dataDir), path.resolve(dataDir))
    assert.equal(path.resolve(status.frontendDist), path.join(installDir, 'resources', 'frontend-dist'))
    assert.equal(new URL(origin).hostname, '127.0.0.1')
    assert.equal(new URL(origin).port, String(port))
    const runtime = await app.evaluate(({ app: electronApp }) => ({
      pid: process.pid,
      userData: electronApp.getPath('userData'),
      locked: electronApp.hasSingleInstanceLock(),
    }))
    assert.equal(path.resolve(runtime.userData), path.resolve(userDataDir))
    assert.equal(runtime.locked, true)
    await saveScreenshot(managerPage, 'packaged-manager-ready.png')

    const children = serviceChildren(runtime.pid, installDir)
    assert.equal(children.length, 1)
    assert.equal(path.basename(children[0].ExecutablePath).toLowerCase(), 'trip-backend.exe')
    assert.equal(isStrictlyWithinPath(path.join(installDir, 'resources', 'backend-runtime'), children[0].ExecutablePath), true)
    assert.doesNotMatch(children[0].CommandLine || '', /desktop_entry\.py|\\\.venv\\|PYTHONPATH/i)
    childPid = Number(children[0].pid)
    assert.equal(fs.statSync(databasePath).isFile(), true)
    assert.equal((await getHealth(origin)).body.status, 'healthy')

    const duplicate = spawnDuplicateDesktop(path.join(installDir, '行旅计划.exe'), userDataDir)
    const duplicateExit = await waitForProcessClose(duplicate)
    assert.equal(duplicateExit.code, 0)
    assert.equal(app.windows().length, 1)
    assert.equal((await managerPage.evaluate(() => window.tripDesktop.getStatus())).phase, 'ready')
    assert.equal(serviceChildren(runtime.pid, installDir).length, 1)
    assert.equal((await getHealth(origin)).body.status, 'healthy')
    await saveScreenshot(managerPage, 'packaged-single-instance.png')

    if (fixture) {
      const { page, authMode: businessAuthMode } = await runBusinessWindow(
        app, managerPage, status, fixture, 'packaged-upgrade-a-workbench-home.png',
      )
      authMode = businessAuthMode
      await page.close()
    }

    const appClosed = waitForAppClose(app)
    await managerPage.getByRole('button', { name: '退出并停止服务' }).click()
    await appClosed
    app = null
    await waitForPortClosed(port)
    await waitForServiceGone(childPid, installDir)
    await waitForPackagedBackendChildrenGone(runtime.pid, installDir)
    assert.equal(digest(configPath), configHash)
    record({
      case: 'owned_packaged_service_and_single_instance',
      outcome: 'passed',
      isolatedPort: port,
      ready: true,
      directFrozenChild: true,
      duplicateExitCode: duplicateExit.code,
      duplicateAddedNoBackend: true,
      listenerClosed: true,
      configUnchanged: true,
    })
    return { port, origin, configHash, authMode }
  } finally {
    await closeAppGracefully(app, managerPage)
    if (origin) await waitForPortClosed(port).catch(() => {})
    if (childPid) await waitForServiceGone(childPid, installDir).catch(() => {})
  }
}

async function runBusinessWindow(app, managerPage, status, fixture = null, screenshotName = 'packaged-empty-workbench-home.png') {
  const { page, origin, authMode } = await waitForPackagedBusinessWindow(app, managerPage, {
    expectedOrigin: status.origin,
    screenshotName,
    stage: 'packaged_business_window',
  })
  assert.equal(origin, status.origin)
  const persistence = fixture ? await verifyBusinessData(page, fixture) : null
  if (fixture) record({ case: 'same_origin_data_readback', outcome: 'passed', authMode, ...persistence })
  return { page, origin, authMode }
}

function inspectQaFixture(dataDir, fixture) {
  return runQaFixture('inspect', [
    '--data-dir', path.resolve(dataDir),
    '--trip-id', fixture.trip_id,
    '--text-item-id', fixture.text_item_id,
    '--image-item-id', fixture.image_item_id,
    '--image-sha256', fixture.image_sha256,
  ])
}

function assertFixtureDomainPreserved(actual, expected) {
  assert.equal(actual.server_identity, expected.server_identity)
  assert.equal(actual.trip_id, expected.trip_id)
  assert.equal(actual.trip_city, expected.trip_city)
  assert.equal(actual.text_item_id, expected.text_item_id)
  assert.equal(actual.text_present, true)
  assert.equal(actual.image_item_id, expected.image_item_id)
  assert.equal(actual.image_sha256, expected.image_sha256)
  assert.deepEqual(actual.jobs, expected.jobs)
  assert.equal(actual.active_job_count, expected.active_job_count)
  assert.equal(actual.schema_sha256, expected.schema_sha256)
  assert.equal(actual.domain_sha256, expected.domain_sha256)
  assert.equal(actual.integrity, 'ok')
  assert.equal(actual.foreign_key_violations, 0)
}

async function runUpgradeAndBackup(installA, installB, {
  testRoot,
  userDataDir,
  dataDir,
  databasePath,
  configPath,
  port,
  fixture,
}) {
  evidence.currentStage = 'fixture_readback_before_upgrade'
  assert.notEqual(port, 8000)
  assert.equal(fs.existsSync(databasePath), true)
  const configHash = digest(configPath)
  const fixtureBeforeA = inspectQaFixture(dataDir, fixture)
  assertFixtureDomainPreserved(fixtureBeforeA, fixture)

  evidence.currentStage = 'directory_replacement_a'
  const appA = await runOwnedReadyAndDuplicate(
    installA, userDataDir, dataDir, configPath, databasePath, port, fixture,
  )
  assert.equal(appA.port, port)
  assert.equal(appA.authMode, 'fresh_login', 'the newly created userData must exercise a real first login')
  assert.equal(digest(configPath), configHash, 'A must not rewrite the external config')
  evidence.currentStage = 'fixture_readback_after_install_a'
  const fixtureAfterA = inspectQaFixture(dataDir, fixture)
  assertFixtureDomainPreserved(fixtureAfterA, fixture)
  assert.equal(fixtureAfterA.data_dir, path.resolve(dataDir))

  const backupDir = path.join(testRoot, '已校验备份 D1')
  const restoredDataDir = path.join(testRoot, '备份恢复后资料')
  evidence.currentStage = 'backup_create'
  runBackupTool(['create', '--database', databasePath, '--destination', backupDir])
  evidence.currentStage = 'backup_verify'
  runBackupTool(['verify', backupDir])
  evidence.currentStage = 'backup_restore'
  runBackupTool(['restore', backupDir, '--destination', restoredDataDir])
  evidence.currentStage = 'backup_verify_after_restore'
  runBackupTool(['verify', backupDir])
  evidence.currentStage = 'fixture_readback_after_restore'
  const restoredBeforeStart = inspectQaFixture(restoredDataDir, fixture)
  assertFixtureDomainPreserved(restoredBeforeStart, fixtureAfterA)
  assert.equal(restoredBeforeStart.logical_sha256, fixtureAfterA.logical_sha256)
  assert.equal(restoredBeforeStart.session_rows, fixtureAfterA.session_rows)

  let app = null
  let managerPage = null
  let origin = null
  let childPid = null
  assert.equal(await portConnects(port), false, 'A must be fully stopped before B starts on the unchanged port')
  try {
    evidence.currentStage = 'directory_replacement_b'
    app = await launchDesktop(path.join(installB, '行旅计划.exe'), userDataDir)
    managerPage = await app.firstWindow()
    const status = await waitForManagerState(managerPage, ['ready'])
    assert.equal(status.phase, 'ready')
    assert.equal(status.origin, appA.origin, 'B must reuse A\'s origin so persisted auth cookies are applicable')
    assert.equal(path.resolve(status.dataDir), path.resolve(dataDir))
    assert.equal(path.resolve(status.frontendDist), path.join(installB, 'resources', 'frontend-dist'))
    origin = status.origin
    const runtimeIdentity = await app.evaluate(({ app: electronApp }) => ({
      userData: electronApp.getPath('userData'),
      locked: electronApp.hasSingleInstanceLock(),
    }))
    assert.equal(path.resolve(runtimeIdentity.userData), path.resolve(userDataDir))
    assert.equal(runtimeIdentity.locked, true)
    const runtimePid = await waitForRuntimePid(app)
    const children = serviceChildren(runtimePid, installB)
    assert.equal(children.length, 1)
    childPid = Number(children[0].pid)
    await saveScreenshot(managerPage, 'packaged-upgrade-manager-ready.png')
    const { page: businessPage, authMode: businessAuthMode } = await runBusinessWindow(
      app, managerPage, status, fixture, 'packaged-upgrade-b-workbench-home.png',
    )
    await businessPage.close()
    assert.equal((await getHealth(origin)).body.status, 'healthy')

    const closed = waitForAppClose(app)
    await managerPage.getByRole('button', { name: '退出并停止服务' }).click()
    await closed
    app = null
    await waitForPortClosed(port)
    await waitForServiceGone(childPid, installB)
    await waitForPackagedBackendChildrenGone(runtimePid, installB)
    assert.equal(digest(configPath), configHash, 'A-to-B directory replacement must not rewrite external config')

    evidence.currentStage = 'fixture_readback_after_install_b'
    const sameDataAfterUpgrade = inspectQaFixture(dataDir, fixture)
    assertFixtureDomainPreserved(sameDataAfterUpgrade, fixtureAfterA)
    assert.ok(sameDataAfterUpgrade.session_rows >= fixtureAfterA.session_rows)
    record({
      case: 'same_schema_directory_replacement',
      outcome: 'passed',
      sameExternalConfigUnchanged: true,
      sameExternalDataRoot: true,
      serverIdentityPreserved: true,
      tripKnowledgeImagePreserved: true,
      businessAuthMode,
      schemaAndDomainSha256Unchanged: true,
      sessionMetadataTrackedSeparately: true,
      sessionRowsBeforeB: fixtureAfterA.session_rows,
      sessionRowsAfterB: sameDataAfterUpgrade.session_rows,
      sqliteIntegrityOk: true,
      foreignKeyViolations: 0,
    })
  } finally {
    await closeAppGracefully(app, managerPage)
    if (origin) await waitForPortClosed(port).catch(() => {})
    if (childPid) await waitForServiceGone(childPid, installB).catch(() => {})
  }

  const restoreUserData = path.join(testRoot, '备份恢复配置 userData')
  const restorePort = await freeLoopbackPort()
  assert.notEqual(restorePort, 8000)
  const restoreConfig = writeConfig(restoreUserData, restoredDataDir, restorePort)
  let restoreApp = null
  let restorePage = null
  let restoreOrigin = null
  let restoreChildPid = null
  try {
    evidence.currentStage = 'backup_restore_runtime'
    restoreApp = await launchDesktop(path.join(installB, '行旅计划.exe'), restoreUserData, restoreConfig)
    restorePage = await restoreApp.firstWindow()
    const status = await waitForManagerState(restorePage, ['ready'])
    assert.equal(status.phase, 'ready')
    assert.equal(path.resolve(status.dataDir), path.resolve(restoredDataDir))
    assert.equal(path.resolve(status.frontendDist), path.join(installB, 'resources', 'frontend-dist'))
    restoreOrigin = status.origin
    assert.equal(
      path.resolve(await restoreApp.evaluate(({ app: electronApp }) => electronApp.getPath('userData'))),
      path.resolve(restoreUserData),
    )
    const runtimePid = await waitForRuntimePid(restoreApp)
    const children = serviceChildren(runtimePid, installB)
    assert.equal(children.length, 1)
    restoreChildPid = Number(children[0].pid)
    const { page: businessPage, authMode: restoreAuthMode } = await runBusinessWindow(
      restoreApp, restorePage, status, fixture,
    )
    assert.equal(restoreAuthMode, 'fresh_login', 'restored data uses a fresh userData and must exercise login')
    await businessPage.close()

    const closed = waitForAppClose(restoreApp)
    await restorePage.getByRole('button', { name: '退出并停止服务' }).click()
    await closed
    restoreApp = null
    await waitForPortClosed(restorePort)
    await waitForServiceGone(restoreChildPid, installB)
    await waitForPackagedBackendChildrenGone(runtimePid, installB)
    evidence.currentStage = 'fixture_readback_after_restore_runtime'
    const restoredAfterStart = inspectQaFixture(restoredDataDir, fixture)
    assertFixtureDomainPreserved(restoredAfterStart, fixtureAfterA)
    record({
      case: 'backup_restore_handoff',
      outcome: 'passed',
      verifiedBackup: true,
      restoredDatabaseReadable: true,
      originalImageSha256Matches: true,
      authMode: restoreAuthMode,
      schemaAndDomainSha256Unchanged: true,
      sessionRowsAfterRestore: restoredAfterStart.session_rows,
    })
  } finally {
    await closeAppGracefully(restoreApp, restorePage)
    if (restoreOrigin) await waitForPortClosed(restorePort).catch(() => {})
    if (restoreChildPid) await waitForServiceGone(restoreChildPid, installB).catch(() => {})
    fs.rmSync(restoreUserData, { recursive: true, force: true })
    fs.rmSync(backupDir, { recursive: true, force: true })
    fs.rmSync(restoredDataDir, { recursive: true, force: true })
  }
}

async function runPortConflictScenario(installDir, userDataDir, dataDir, configPath) {
  evidence.currentStage = 'occupied_port'
  const previousConfig = fs.readFileSync(configPath, 'utf8')
  const port = await freeLoopbackPort()
  assert.notEqual(port, 8000)
  fs.writeFileSync(configPath, previousConfig.replace(/^PORT=.*$/m, `PORT=${port}`), 'utf8')
  const databasePath = path.join(dataDir, 'trip_planner.sqlite3')
  const hashBefore = digest(databasePath)
  const fixtureListener = await openHeldPort(port)
  let app = null
  let page = null
  try {
    app = await launchDesktop(path.join(installDir, '行旅计划.exe'), userDataDir)
    page = await app.firstWindow()
    const status = await waitForManagerState(page, ['error'])
    assert.equal(status.errorCode, 'address_in_use')
    assert.equal(status.phase, 'error')
    assert.equal(fixtureListener.listening, true)
    assert.equal(digest(databasePath), hashBefore)
    const parentPid = await waitForRuntimePid(app)
    assert.equal(serviceChildren(parentPid, installDir).length, 0)
    await saveScreenshot(page, 'packaged-port-conflict.png')
    const closed = waitForAppClose(app)
    await page.getByRole('button', { name: '退出并停止服务' }).click()
    await closed
    app = null
    assert.equal(fixtureListener.listening, true)
    await waitForPackagedBackendChildrenGone(parentPid, installDir)
    assertPackagedBackendChildCounts(parentPid, installDir, { serve: 0, control: 0, inspect: 0, other: 0 }, 'occupied_port_after_exit')
    record({ case: 'occupied_port', outcome: 'passed', errorCode: status.errorCode, databaseUnchanged: true, foreignListenerStillAlive: true })
  } finally {
    await closeAppGracefully(app, page)
    if (fixtureListener.listening) await new Promise((resolve) => fixtureListener.close(resolve))
    fs.writeFileSync(configPath, previousConfig, 'utf8')
  }
}

async function main() {
  let testRootInfo = null
  try {
    assert.equal(process.platform, 'win32')
    const packageDir = parsePackageDir(process.argv.slice(2))
    const { executable, manifest } = validatePackage(packageDir)
    evidence.packageManifestValid = true
    const runtimeManifest = validateRuntimeManifest(path.join(packageDir, 'resources', 'backend-runtime'))
    verifyRuntimeSourceHashes(runtimeManifest, REPOSITORY_ROOT)
    evidence.electronVersion = manifest.build.electron
    evidence.runtimeManifestValid = true
    testRootInfo = createIsolatedRoot()
    evidence._testRoot = testRootInfo.testRoot
    QA_ENV_ROOT = testRootInfo.testRoot

    const installA = path.join(testRootInfo.testRoot, '程序目录 A 行旅计划')
    const installB = path.join(testRootInfo.testRoot, '程序目录 B 行旅计划')
    copyPackage(packageDir, installA)
    copyPackage(packageDir, installB)
    assert.equal(isWithinPath(REPOSITORY_ROOT, installA), false)
    assert.equal(isWithinPath(installA, REPOSITORY_ROOT), false)
    assert.equal(isWithinPath(REPOSITORY_ROOT, installB), false)
    assert.equal(isWithinPath(installB, REPOSITORY_ROOT), false)

    await runMissingConfiguration(installA)
    await runMissingDatabase(installA)
    await runPackagedFirstSetupSaveAndColdRestart(installA, testRootInfo.testRoot, installB)

    const userData = path.join(testRootInfo.testRoot, '外置配置 userData')
    const dataDir = path.join(testRootInfo.testRoot, '外置行程资料 data')
    const databasePath = writeEmptyExistingDatabase(dataDir)
    const port = await freeLoopbackPort()
    assert.notEqual(port, 8000)
    const configPath = writeConfig(userData, dataDir, port)
    const configHash = digest(configPath)
    const initial = await runOwnedReadyAndDuplicate(installA, userData, dataDir, configPath, databasePath, port)
    assert.equal(digest(configPath), configHash)

    evidence.currentStage = 'fixture_seed'
    const seeded = runQaFixture('seed', ['--data-dir', path.resolve(dataDir)])
    assert.equal(seeded.integrity, 'ok')
    assert.equal(seeded.foreign_key_violations, 0)
    assert.equal(seeded.schema_version, seeded.latest_schema_version)
    assert.deepEqual(seeded.jobs, EXPECTED_FIXTURE_JOBS)
    assert.equal(seeded.active_job_count, 0)
    record({
      case: 'isolated_sample_job_lifecycle',
      outcome: 'passed',
      queuedJobsCancelledThroughRepository: 2,
      activeJobs: 0,
      extractionCompleted: false,
    })
    await runPortConflictScenario(installA, userData, dataDir, configPath)
    evidence.currentStage = 'fixture_readback_after_port_conflict'
    const postConflict = runQaFixture('inspect', [
      '--data-dir', path.resolve(dataDir),
      '--trip-id', seeded.trip_id,
      '--text-item-id', seeded.text_item_id,
      '--image-item-id', seeded.image_item_id,
      '--image-sha256', seeded.image_sha256,
    ])
    assertFixtureDomainPreserved(postConflict, seeded)

    await runUpgradeAndBackup(installA, installB, {
      testRoot: testRootInfo.testRoot,
      userDataDir: userData,
      dataDir,
      databasePath,
      configPath,
      port: initial.port,
      fixture: seeded,
    })
    assert.ok(initial.port > 0)
    record({
      case: 'portable_install_isolation',
      outcome: 'passed',
      installsOutsideRepository: true,
      installPathHasSpacesAndNonAscii: true,
      packageResourcesVerified: true,
      port8000Used: false,
    })
    evidence.outcome = 'passed'
  } catch (error) {
    evidence.outcome = 'failed'
    evidence.failure = { stage: evidence.currentStage, code: safeErrorCode(error), ...safeFailureSummary(error) }
    process.exitCode = 1
  } finally {
    evidence.finishedAt = new Date().toISOString()
    delete evidence._testRoot
    fs.writeFileSync(EVIDENCE_REPORT, `${JSON.stringify(evidence, null, 2)}\n`, 'utf8')
    if (testRootInfo) fs.rmSync(testRootInfo.base, { recursive: true, force: true })
    QA_ENV_ROOT = null
    console.log(`Evidence directory: ${EVIDENCE_DIR}`)
    console.log(`Evidence report: ${EVIDENCE_REPORT}`)
    console.log(`Packaged D1 Electron outcome: ${evidence.outcome}`)
  }
}

void main()
