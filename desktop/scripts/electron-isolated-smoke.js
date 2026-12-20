const assert = require('node:assert/strict')
const childProcess = require('node:child_process')
const fs = require('node:fs')
const http = require('node:http')
const net = require('node:net')
const os = require('node:os')
const path = require('node:path')
const { createQaPythonEnvironment, resolveQaPythonRuntime } = require('./qa-python-runtime')
const { parseQaFixtureResult, requireQaPythonSuccess, runQaPythonProcess } = require('./qa-python-runner')

delete process.env.ELECTRON_RUN_AS_NODE
delete process.env.NODE_OPTIONS

const REPO_ROOT = path.resolve(__dirname, '..', '..')
const DESKTOP_ROOT = path.resolve(REPO_ROOT, 'desktop')
const FRONTEND_DIST = path.resolve(REPO_ROOT, 'frontend', 'dist')
const ELECTRON_EXE = path.resolve(DESKTOP_ROOT, 'node_modules', 'electron', 'dist', 'electron.exe')
const PASSWORD = 'desktop-isolated-test-password'
const SETUP_LLM_KEY = 'isolated-llm-key-not-real'
const SETUP_AMAP_KEY = 'isolated-amap-key-not-real'
const ROTATED_LLM_KEY = 'isolated-rotated-llm-key-not-real'
const SETUP_EXTRACTION_KEY = 'isolated-extractor-key-not-real'
const SETUP_OCR_KEY = 'isolated-ocr-key-not-real'
const QA_SEED_SCRIPT = path.resolve(DESKTOP_ROOT, 'scripts', 'seed-packaged-qa.py')
const PLAYWRIGHT = require(path.join(REPO_ROOT, 'frontend', 'node_modules', 'playwright'))
const { _electron: electron } = PLAYWRIGHT
const EVIDENCE_ROOT = path.resolve(
  process.env.TRIP_DESKTOP_EVIDENCE_DIR
    || path.join(process.env.LOCALAPPDATA || os.tmpdir(), 'TripPlanner', 'M0Toolchain', 'logs'),
)
fs.mkdirSync(EVIDENCE_ROOT, { recursive: true })
const EVIDENCE_DIR = fs.mkdtempSync(path.join(EVIDENCE_ROOT, `desktop-d0-electron-${Date.now()}-`))
const EVIDENCE_REPORT = path.join(EVIDENCE_DIR, 'result.json')
const evidence = {
  suite: 'desktop-d0-isolated-electron',
  startedAt: new Date().toISOString(),
  finishedAt: null,
  electronVersion: null,
  outcome: 'running',
  currentStage: 'runtime_validation',
  isolation: {
    explicitTemporaryConfig: true,
    temporaryDataAndUserData: true,
    providerConfigured: false,
    providerParametersAreFake: true,
    port8000Used: false,
    formalDatabaseRead: false,
  },
  results: [],
  screenshots: [],
  diagnostics: {},
  failure: null,
}

function safeErrorSummary(error) {
  let message = String(error && error.message ? error.message : 'isolated_test_failed')
  for (const secret of [
    PASSWORD, SETUP_LLM_KEY, SETUP_AMAP_KEY, ROTATED_LLM_KEY,
    SETUP_EXTRACTION_KEY, SETUP_OCR_KEY,
  ]) {
    message = message.replaceAll(secret, '[redacted]')
  }
  message = message
    .replace(/(?:[A-Za-z]:\\[^\r\n]+)/g, '[local path]')
    .slice(0, 1200)
  return { name: error && error.name ? String(error.name).slice(0, 80) : 'Error', message }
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

async function captureFirstProfileFailure(page, testCase) {
  const diagnostic = {
    managerPageOpen: false,
    temporaryConfigurationExists: Boolean(testCase?.configPath && fs.existsSync(testCase.configPath)),
    temporaryDatabaseExists: Boolean(testCase?.dataDir
      && fs.existsSync(path.join(testCase.dataDir, 'trip_planner.sqlite3'))),
  }
  if (!page || page.isClosed()) return diagnostic

  diagnostic.managerPageOpen = true
  diagnostic.screenshotCaptured = Boolean(await saveScreenshot(page, 'api-setup-first-profile-failure.png'))
  try {
    diagnostic.safeDom = await page.evaluate(() => {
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
        fieldsetsDisabled: Array.from(document.querySelectorAll('#configuration-form fieldset'), (field) => field.disabled === true),
      }
    })
  } catch {
    diagnostic.safeDomUnavailable = true
  }
  try {
    diagnostic.safeServiceStatus = await page.evaluate(async () => {
      const status = await window.tripDesktop.getStatus()
      const safeCode = typeof status?.errorCode === 'string' && /^[a-z0-9_]{1,64}$/.test(status.errorCode)
        ? status.errorCode
        : null
      return {
        phase: typeof status?.phase === 'string' ? status.phase : null,
        errorCode: safeCode,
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

function recordResult(result) {
  evidence.results.push(Object.freeze(result))
}

function setStage(stage) {
  evidence.currentStage = stage
}

function assertTestRuntime() {
  assert.ok(fs.existsSync(ELECTRON_EXE), 'Electron runtime is not installed in desktop/node_modules')
  assert.ok(fs.existsSync(FRONTEND_DIST) && fs.statSync(FRONTEND_DIST).isDirectory(), 'Existing frontend/dist is required')
  assert.ok(fs.existsSync(path.join(FRONTEND_DIST, 'index.html')), 'Existing frontend/dist/index.html is required')
  const electronPackage = JSON.parse(fs.readFileSync(path.join(DESKTOP_ROOT, 'node_modules', 'electron', 'package.json'), 'utf8'))
  evidence.electronVersion = electronPackage.version
}

function makeElectronEnvironment() {
  const allowed = [
    'APPDATA', 'HOMEDRIVE', 'HOMEPATH', 'LOCALAPPDATA', 'PATH', 'SYSTEMROOT',
    'TEMP', 'TMP', 'USERPROFILE', 'WINDIR',
  ]
  const env = {}
  for (const key of allowed) {
    if (typeof process.env[key] === 'string') env[key] = process.env[key]
  }
  delete env.ELECTRON_RUN_AS_NODE
  delete env.NODE_OPTIONS
  delete env.PYTHONPATH
  return env
}

function makeTempCase() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-planner-desktop-e2e-'))
  const dataDir = path.join(root, 'data')
  const userDataDir = path.join(root, 'user-data')
  fs.mkdirSync(dataDir, { recursive: true })
  fs.mkdirSync(userDataDir, { recursive: true })
  return { root, dataDir, userDataDir }
}

function makeFreshUserCase() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-planner-desktop-first-run-'))
  const userDataDir = path.join(root, 'user-data')
  fs.mkdirSync(userDataDir, { recursive: true })
  return {
    root,
    userDataDir,
    dataDir: path.join(userDataDir, 'data'),
    configPath: path.join(userDataDir, 'config', 'desktop.env'),
  }
}

async function startFakeModelProvider() {
  let requestCount = 0
  const server = http.createServer((_request, response) => {
    requestCount += 1
    response.writeHead(503, { 'content-type': 'application/json' })
    response.end('{"error":"isolated fake endpoint; no provider use expected"}')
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

function runQaFixture(testRoot, args) {
  const python = resolveQaPythonRuntime(REPO_ROOT)
  const env = createQaPythonEnvironment(REPO_ROOT, testRoot)
  const result = runQaPythonProcess(python, [QA_SEED_SCRIPT, ...args], {
    cwd: path.resolve(REPO_ROOT, 'backend'),
    env,
    timeout: 60000,
  })
  return parseQaFixtureResult(result)
}

function initializeExistingTempDatabase(testRoot, dataDir) {
  const python = resolveQaPythonRuntime(REPO_ROOT)
  const backendRoot = path.resolve(REPO_ROOT, 'backend')
  const setupCode = [
    'import sys',
    `sys.path.insert(0, ${JSON.stringify(backendRoot)})`,
    'from pathlib import Path',
    'from app.db import Database',
    'from app.repositories.server_identity_repository import ServerIdentityRepository',
    `database = Database(Path(${JSON.stringify(path.resolve(dataDir))}))`,
    'database.initialize()',
    'ServerIdentityRepository(database).get_or_create()',
  ].join('\n')
  const result = runQaPythonProcess(python, ['-I', '-X', 'utf8', '-c', setupCode], {
    cwd: backendRoot,
    env: createQaPythonEnvironment(REPO_ROOT, testRoot),
    timeout: 60000,
  })
  requireQaPythonSuccess(result)
}

async function holdControlLock(testRoot, userDataDir, durationMs = 3500) {
  const lockPath = path.resolve(userDataDir, '.trip-planner-control.lock')
  assert.equal(fs.existsSync(lockPath), true, 'settings read must create the profile control lock')
  const python = resolveQaPythonRuntime(REPO_ROOT)
  const backendRoot = path.resolve(REPO_ROOT, 'backend')
  const script = [
    'import msvcrt',
    'import sys',
    'import time',
    'with open(sys.argv[1], "r+b") as stream:',
    '    stream.seek(0)',
    '    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)',
    '    print("locked", flush=True)',
    `    time.sleep(${durationMs / 1000})`,
    '    stream.seek(0)',
    '    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)',
  ].join('\n')
  const child = childProcess.spawn(python, ['-I', '-X', 'utf8', '-c', script, lockPath], {
    cwd: backendRoot,
    env: createQaPythonEnvironment(REPO_ROOT, testRoot),
    shell: false,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  let output = ''
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      try { child.kill() } catch {}
      reject(new Error('test-owned profile lock did not become ready'))
    }, 10000)
    child.stdout.on('data', (chunk) => {
      output += chunk.toString('utf8')
      if (output.trim() === 'locked') {
        clearTimeout(timer)
        resolve({ child, lockPath })
      }
    })
    child.stderr.on('data', () => {})
    child.once('error', () => {
      clearTimeout(timer)
      reject(new Error('test-owned profile lock process failed'))
    })
    child.once('close', (code) => {
      if (output.trim() === 'locked') return
      clearTimeout(timer)
      reject(new Error(`test-owned profile lock exited before locking (${Number.isInteger(code) ? code : 'unknown'})`))
    })
  })
}

function writeConfig(testCase, port) {
  assert.notEqual(port, 8000, 'Isolated Electron tests must never use port 8000')
  const configPath = path.join(testCase.root, 'desktop-isolated.env')
  const values = {
    APP_ENV: 'production',
    APP_ACCESS_PASSWORD: PASSWORD,
    APP_DATA_DIR: path.resolve(testCase.dataDir),
    APP_FRONTEND_DIST: FRONTEND_DIST,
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

function freeLoopbackPort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port
      server.close((error) => error ? reject(error) : resolve(port))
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

async function launchDesktop(configPath, userDataDir) {
  return electron.launch({
    executablePath: ELECTRON_EXE,
    args: [
      DESKTOP_ROOT,
      '--trip-config', path.resolve(configPath),
      '--trip-user-data-dir', path.resolve(userDataDir),
    ],
    cwd: DESKTOP_ROOT,
    env: makeElectronEnvironment(),
    timeout: 90000,
    acceptDownloads: false,
  })
}

function spawnDuplicateDesktop(configPath, userDataDir) {
  return childProcess.spawn(ELECTRON_EXE, [
    DESKTOP_ROOT,
    '--trip-config', path.resolve(configPath),
    '--trip-user-data-dir', path.resolve(userDataDir),
  ], {
    cwd: DESKTOP_ROOT,
    env: makeElectronEnvironment(),
    shell: false,
    windowsHide: true,
    stdio: 'ignore',
  })
}

function waitForProcessClose(child, timeout = 15000) {
  return new Promise((resolve, reject) => {
    let settled = false
    const finish = (callback, value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      callback(value)
    }
    const timer = setTimeout(() => finish(reject, new Error('duplicate Electron process did not exit')), timeout)
    child.once('error', (error) => finish(reject, new Error(`duplicate Electron spawn failed: ${error.code || 'unknown'}`)))
    child.once('close', (code, signal) => finish(resolve, { code, signal }))
    if (child.exitCode !== null || child.signalCode !== null) {
      queueMicrotask(() => finish(resolve, { code: child.exitCode, signal: child.signalCode }))
    }
  })
}

async function waitForReady(page, timeout = 60000, screenshotName = 'manager-readiness-timeout.png') {
  await page.locator('#status-dot').waitFor({ state: 'attached', timeout })
  try {
    await page.waitForFunction(
      () => ['ready', 'error'].includes(document.getElementById('status-dot')?.dataset.phase),
      null,
      { timeout },
    )
  } catch (error) {
    await saveScreenshot(page, screenshotName)
    const dom = await page.evaluate(() => ({
      phase: document.getElementById('status-dot')?.dataset.phase || null,
      title: document.getElementById('status-title')?.textContent || null,
      message: document.getElementById('status-message')?.textContent || null,
      managerBridge: typeof window.tripDesktop,
      viewModule: typeof window.TripPlannerManagerView,
    })).catch(() => ({ phase: null, title: null, message: null, managerBridge: 'unavailable', viewModule: 'unavailable' }))
    const status = await page.evaluate(async () => {
      if (!window.tripDesktop || typeof window.tripDesktop.getStatus !== 'function') return null
      const value = await window.tripDesktop.getStatus()
      return {
        phase: value.phase,
        stage: value.stage,
        errorCode: value.errorCode,
        host: value.host,
        port: value.port,
        origin: value.origin,
        configExists: value.configExists,
        llmConfigured: value.llmConfigured,
        amapConfigured: value.amapConfigured,
        workerEnabled: value.workerEnabled,
      }
    }).catch(() => null)
    throw new Error(`backend_readiness_timeout dom=${JSON.stringify(dom)} status=${JSON.stringify(status)}; ${error.message}`)
  }
  const status = await page.evaluate(async () => window.tripDesktop.getStatus())
  if (status.phase !== 'ready') {
    const safe = {
      phase: status.phase,
      stage: status.stage,
      errorCode: status.errorCode,
      host: status.host,
      port: status.port,
      origin: status.origin,
      configExists: status.configExists,
      llmConfigured: status.llmConfigured,
      amapConfigured: status.amapConfigured,
      workerEnabled: status.workerEnabled,
    }
    throw new Error(`backend_not_ready ${JSON.stringify(safe)}`)
  }
  return status
}

async function waitForBusinessLanding(page, stagePrefix) {
  setStage(`${stagePrefix}_login_or_home_ready`)
  await page.waitForFunction(
    () => {
      const loginReady = location.pathname === '/login'
        && document.querySelector('.login-title')?.textContent?.trim() === '访问旅行助手'
      const homeReady = location.pathname === '/'
        && document.querySelector('.form-intro p')?.textContent?.trim() === '新建旅程'
      return loginReady || homeReady
    },
    null,
    { timeout: 30000 },
  )
  const mode = await page.evaluate(() => {
    if (location.pathname === '/login'
      && document.querySelector('.login-title')?.textContent?.trim() === '访问旅行助手') return 'login'
    if (location.pathname === '/'
      && document.querySelector('.form-intro p')?.textContent?.trim() === '新建旅程') return 'session_reused'
    return 'unready'
  })
  assert.ok(mode === 'login' || mode === 'session_reused', 'the business window must be on the login or Home route')
  return mode
}

async function waitForBusinessHome(page, stagePrefix) {
  setStage(`${stagePrefix}_home_ready`)
  await page.waitForFunction(
    () => location.pathname === '/'
      && document.querySelector('.form-intro p')?.textContent?.trim() === '新建旅程',
    null,
    { timeout: 20000 },
  )
}

async function authenticateAndVerifyBusinessSession(page, password, stagePrefix, recordMode) {
  const mode = await waitForBusinessLanding(page, stagePrefix)
  if (typeof recordMode === 'function') recordMode(mode)
  if (mode === 'login') {
    setStage(`${stagePrefix}_login_heading`)
    await page.getByRole('heading', { name: '访问旅行助手' }).waitFor({ timeout: 10000 })
    await page.locator('input[type="password"]').fill(password)
    setStage(`${stagePrefix}_login_submit`)
    await page.locator('form button[type="submit"]').first().click()
  }
  await waitForBusinessHome(page, stagePrefix)

  setStage(`${stagePrefix}_session_endpoint`)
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
  assert.equal(session.status, 200, 'the business window must verify its session through the real same-origin API')
  assert.equal(session.authenticated, true)

  setStage(`${stagePrefix}_preload_boundary`)
  assert.equal(await page.evaluate(() => typeof window.tripDesktop), 'undefined')
  return mode
}

function waitForAppClose(electronApp, timeout = 30000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Electron app did not exit')), timeout)
    electronApp.once('close', () => {
      clearTimeout(timer)
      resolve()
    })
  })
}

function waitForNewWindow(electronApp, timeout = 20000) {
  return new Promise((resolve, reject) => {
    const onWindow = (page) => {
      clearTimeout(timer)
      resolve(page)
    }
    const timer = setTimeout(() => {
      electronApp.removeListener('window', onWindow)
      reject(new Error('Electron did not open the expected new window before the deadline'))
    }, timeout)
    electronApp.once('window', onWindow)
  })
}

function getHealth(origin, timeout = 1500) {
  return new Promise((resolve, reject) => {
    const request = http.get(`${origin}/health`, { timeout }, (response) => {
      const chunks = []
      response.on('data', (chunk) => chunks.push(chunk))
      response.on('end', () => {
        try {
          resolve({ statusCode: response.statusCode, body: JSON.parse(Buffer.concat(chunks).toString('utf8')) })
        } catch {
          reject(new Error('Health response was not JSON'))
        }
      })
    })
    request.once('timeout', () => request.destroy(new Error('Health request timed out')))
    request.once('error', reject)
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

async function waitForPortClosed(port, timeout = 10000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    if (!(await portConnects(port, 250))) return
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  throw new Error(`Owned service port ${port} remained open after app exit`)
}

function queryPowerShellJson(script) {
  const encoded = Buffer.from(script, 'utf16le').toString('base64')
  const output = childProcess.execFileSync('powershell.exe', [
    '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encoded,
  ], {
    encoding: 'utf8',
    windowsHide: true,
    timeout: 15000,
    stdio: ['ignore', 'pipe', 'pipe'],
  }).trim()
  if (!output) return []
  const result = JSON.parse(output)
  return Array.isArray(result) ? result : [result]
}

function ownedDesktopChildrenOf(parentPid) {
  assert.ok(Number.isInteger(parentPid) && parentPid > 0)
  const script = [
    `$parentPid = ${parentPid}`,
    '$items = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $parentPid" |',
    "  Where-Object { $_.CommandLine -and $_.CommandLine.Contains('desktop_entry.py') } |",
    '  Select-Object @{Name="pid";Expression={$_.ProcessId}}, ParentProcessId, CommandLine)',
    'if ($items.Count -eq 0) { "[]" } else { ConvertTo-Json -InputObject $items -Compress -Depth 3 }',
  ].join('\n')
  return queryPowerShellJson(script)
}

function classifyDesktopChild(record) {
  const commandLine = String(record && record.CommandLine || '')
  const match = commandLine.match(/(?:^|[\\/])desktop_entry\.py["']?\s+(serve|control|inspect)(?:\s|$)/i)
  return match ? match[1].toLowerCase() : 'other'
}

function countOwnedDesktopChildRecords(children) {
  const counts = { total: 0, serve: 0, control: 0, inspect: 0, other: 0 }
  for (const child of children) {
    counts.total += 1
    counts[classifyDesktopChild(child)] += 1
  }
  return counts
}

function ownedDesktopChildCounts(parentPid) {
  return countOwnedDesktopChildRecords(ownedDesktopChildrenOf(parentPid))
}

function recordOwnedDesktopChildCounts(label, parentPid, children = null) {
  const counts = countOwnedDesktopChildRecords(children || ownedDesktopChildrenOf(parentPid))
  evidence.diagnostics.ownedDesktopChildCounts = evidence.diagnostics.ownedDesktopChildCounts || {}
  evidence.diagnostics.ownedDesktopChildCounts[label] = counts
  return counts
}

function assertServeChildCount(parentPid, expected, label) {
  const children = ownedDesktopChildrenOf(parentPid)
  const counts = recordOwnedDesktopChildCounts(label, parentPid, children)
  assert.equal(counts.other, 0, `${label}: found an unclassified owned backend command; category counts=${JSON.stringify(counts)}`)
  assert.equal(counts.serve, expected, `${label}: expected ${expected} owned serve child; category counts=${JSON.stringify(counts)}`)
  return children.filter((child) => classifyDesktopChild(child) === 'serve')
}

function serviceChildrenOf(parentPid) {
  return ownedDesktopChildrenOf(parentPid).filter((child) => classifyDesktopChild(child) === 'serve')
}

async function waitForNoOwnedDesktopChildren(parentPid, label, timeout = 10000) {
  const deadline = Date.now() + timeout
  let counts = ownedDesktopChildCounts(parentPid)
  while (counts.total > 0 && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 150))
    counts = ownedDesktopChildCounts(parentPid)
  }
  evidence.diagnostics.ownedDesktopChildCounts = evidence.diagnostics.ownedDesktopChildCounts || {}
  evidence.diagnostics.ownedDesktopChildCounts[label] = counts
  assert.equal(counts.total, 0, `${label}: owned backend subprocesses remained after app exit; category counts=${JSON.stringify(counts)}`)
  return counts
}

function processByPid(pid) {
  assert.ok(Number.isInteger(pid) && pid > 0)
  const script = [
    `$targetPid = ${pid}`,
    '$item = Get-CimInstance Win32_Process -Filter "ProcessId = $targetPid" | Select-Object @{Name="pid";Expression={$_.ProcessId}}, CommandLine',
    'if ($null -eq $item) { "[]" } else { ConvertTo-Json -InputObject $item -Compress -Depth 3 }',
  ].join('\n')
  return queryPowerShellJson(script)
}

async function waitForPidGone(pid, timeout = 15000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const records = processByPid(pid)
    if (!records.some((record) => String(record.CommandLine || '').includes('desktop_entry.py'))) return
    await new Promise((resolve) => setTimeout(resolve, 200))
  }
  throw new Error('test-owned Python child did not exit after parent EOF')
}

async function closeAppGracefully(electronApp, managerPage) {
  if (!electronApp) return
  let closePromise
  const acceptTestCleanupPrompt = (dialog) => { void dialog.accept() }
  try {
    closePromise = waitForAppClose(electronApp, 30000)
    if (managerPage && !managerPage.isClosed()) {
      managerPage.on('dialog', acceptTestCleanupPrompt)
      const exit = managerPage.getByRole('button', { name: '退出并停止服务' })
      if (await exit.count()) await exit.click({ timeout: 3000 })
    }
    await closePromise
  } catch {
    try {
      await electronApp.close()
    } catch {}
  } finally {
    if (managerPage && !managerPage.isClosed()) managerPage.off('dialog', acceptTestCleanupPrompt)
  }
}

async function runOwnedServiceAndWorkbench() {
  setStage('owned_service_start')
  const testCase = makeTempCase()
  const port = await freeLoopbackPort()
  const configPath = writeConfig(testCase, port)
  initializeExistingTempDatabase(testCase.root, testCase.dataDir)
  let electronApp = null
  let managerPage = null
  let origin = null
  let childPid = null
  try {
    electronApp = await launchDesktop(configPath, testCase.userDataDir)
    managerPage = await electronApp.firstWindow()
    setStage('manager_window_load')
    await managerPage.getByRole('heading', { name: '行旅计划' }).waitFor()
    await waitForReady(managerPage)
    const configuration = await managerPage.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(configuration.ok, true)
    assert.equal(await managerPage.locator('#discard-configuration').isDisabled(), true)
    setStage('manager_ready')

    const state = await managerPage.evaluate(() => window.tripDesktop.getStatus())
    assert.equal(state.phase, 'ready')
    assert.equal(state.port, port)
    assert.equal(state.dataDir, path.resolve(testCase.dataDir))
    assert.equal(state.frontendDist, FRONTEND_DIST)
    assert.equal(state.llmConfigured, false)
    assert.equal(state.amapConfigured, false)
    assert.equal(state.mobileEnabled, false)
    assert.equal(state.workerEnabled, false)
    origin = state.origin
    assert.equal(new URL(origin).hostname, '127.0.0.1')
    assert.equal(new URL(origin).port, String(port))

    const appInfo = await electronApp.evaluate(({ app }) => ({
      pid: process.pid,
      userData: app.getPath('userData'),
      hasSingleInstanceLock: app.hasSingleInstanceLock(),
    }))
    assert.equal(path.resolve(appInfo.userData), path.resolve(testCase.userDataDir))
    assert.equal(appInfo.hasSingleInstanceLock, true)
    await saveScreenshot(managerPage, 'owned-manager-ready.png')
    const children = assertServeChildCount(appInfo.pid, 1, 'owned_service_ready')
    assert.match(children[0].CommandLine, /desktop_entry\.py.*serve/i)
    assert.ok(children[0].CommandLine.toLowerCase().includes(configPath.toLowerCase()))
    childPid = Number(children[0].pid)

    const health = await getHealth(origin)
    assert.equal(health.statusCode, 200)
    assert.equal(health.body.status, 'healthy')

    const businessWindowPromise = waitForNewWindow(electronApp)
    await managerPage.getByRole('button', { name: '打开规划工作台' }).click()
    const businessPage = await businessWindowPromise
    setStage('business_window_same_origin')
    await businessPage.waitForLoadState('domcontentloaded')
    assert.equal(new URL(businessPage.url()).origin, origin)
    assert.equal(await businessPage.evaluate(() => typeof window.tripDesktop), 'undefined')

    await businessPage.getByRole('heading', { name: '访问旅行助手' }).waitFor()
    await saveScreenshot(businessPage, 'owned-business-login.png')
    await businessPage.locator('input[type="password"]').fill(PASSWORD)
    setStage('business_cookie_login')
    const submitButton = businessPage.locator('form button[type="submit"]').first()
    assert.equal(await submitButton.count(), 1, 'the same-origin login form must expose one submit button')
    await submitButton.click()
    await businessPage.getByText('新建旅程', { exact: true }).waitFor({ timeout: 20000 })
    assert.equal(new URL(businessPage.url()).origin, origin)
    assert.ok(await businessPage.getByText('目的地城市', { exact: true }).count())
    const cookies = await businessPage.context().cookies(origin)
    assert.ok(cookies.some((cookie) => cookie.name === 'trip_session' && cookie.httpOnly))
    await saveScreenshot(businessPage, 'owned-business-home.png')

    setStage('business_close_keeps_service')
    await businessPage.close()
    assert.equal((await getHealth(origin)).body.status, 'healthy', 'closing the unprivileged business window must not stop the service')
    assertServeChildCount(appInfo.pid, 1, 'owned_service_after_business_close')

    setStage('graceful_exit')
    const appClosed = waitForAppClose(electronApp)
    await managerPage.getByRole('button', { name: '退出并停止服务' }).click()
    await appClosed
    electronApp = null
    await waitForPortClosed(port)
    const childAfterExit = processByPid(childPid)
    assert.equal(childAfterExit.length, 0, 'the owned Python child must exit before Electron closes')
    await waitForNoOwnedDesktopChildren(appInfo.pid, 'owned_service_after_exit')
    assert.ok(fs.existsSync(path.join(testCase.dataDir, 'trip_planner.sqlite3')))
    recordResult({
      case: 'owned_service_workbench',
      outcome: 'passed',
      isolatedPort: port,
      managerIpcReady: true,
      sameOriginCookieLogin: true,
      businessPreloadAbsent: true,
      ownedServeChildrenAtReady: children.length,
      ownedPythonChildExited: childAfterExit.length === 0,
      listenerClosedAfterExit: true,
    })
  } finally {
    await closeAppGracefully(electronApp, managerPage)
    if (origin) await waitForPortClosed(port).catch(() => {})
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
}

async function runPortConflict() {
  setStage('occupied_port')
  const testCase = makeTempCase()
  const port = await freeLoopbackPort()
  assert.notEqual(port, 8000)
  const configPath = writeConfig(testCase, port)
  initializeExistingTempDatabase(testCase.root, testCase.dataDir)
  const originalData = runQaFixture(testCase.root, ['seed', '--data-dir', testCase.dataDir])
  const fixture = await openHeldPort(port)
  let electronApp = null
  let managerPage = null
  let mainPid = null
  try {
    electronApp = await launchDesktop(configPath, testCase.userDataDir)
    managerPage = await electronApp.firstWindow()
    await managerPage.locator('#status-dot').waitFor({ state: 'attached', timeout: 15000 })
    await managerPage.waitForFunction(
      () => document.getElementById('status-dot')?.dataset.phase === 'error',
      null,
      { timeout: 30000 },
    )
    const state = await managerPage.evaluate(() => window.tripDesktop.getStatus())
    const configuration = await managerPage.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(configuration.ok, true)
    const appInfo = await electronApp.evaluate(({ app }) => ({ pid: process.pid }))
    mainPid = appInfo.pid
    assertServeChildCount(mainPid, 0, 'port_conflict_before_exit')
    evidence.diagnostics = evidence.diagnostics || {}
    evidence.diagnostics.portConflict = {
      phase: state.phase,
      stage: state.stage,
      errorCode: state.errorCode,
      host: state.host,
      port: state.port,
      origin: state.origin,
      dataDirectoryIsTemporary: state.dataDir === path.resolve(testCase.dataDir),
    }
    await saveScreenshot(managerPage, 'port-conflict.png')
    assert.equal(state.phase, 'error')
    assert.equal(state.errorCode, 'address_in_use')
    assert.equal(state.dataDir, path.resolve(testCase.dataDir))
    assert.equal(fs.existsSync(path.join(testCase.dataDir, 'trip_planner.sqlite3')), true)
    assert.equal(fixture.listening, true)

    const appClosed = waitForAppClose(electronApp)
    await managerPage.getByRole('button', { name: '退出并停止服务' }).click()
    await appClosed
    electronApp = null
    await waitForNoOwnedDesktopChildren(mainPid, 'port_conflict_after_exit')
    assert.equal(fixture.listening, true, 'the foreign port owner must remain untouched')
    const preserved = runQaFixture(testCase.root, [
      'inspect', '--data-dir', testCase.dataDir,
      '--trip-id', originalData.trip_id,
      '--text-item-id', originalData.text_item_id,
      '--image-item-id', originalData.image_item_id,
      '--image-sha256', originalData.image_sha256,
    ])
    assert.equal(preserved.server_identity, originalData.server_identity)
    assert.equal(preserved.domain_sha256, originalData.domain_sha256)
    assert.equal(preserved.image_sha256, originalData.image_sha256)
    recordResult({
      case: 'occupied_port',
      outcome: 'passed',
      isolatedPort: port,
      errorCode: state.errorCode,
      databasePreserved: preserved.domain_sha256 === originalData.domain_sha256,
      identityPreserved: preserved.server_identity === originalData.server_identity,
      foreignListenerStillAlive: fixture.listening,
    })
  } finally {
    await closeAppGracefully(electronApp, managerPage)
    if (fixture.listening) await new Promise((resolve) => fixture.close(resolve))
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
}

async function runExistingProfileMissingDatabase() {
  setStage('existing_profile_missing_database')
  const testCase = makeTempCase()
  const port = await freeLoopbackPort()
  const configPath = writeConfig(testCase, port)
  assert.notEqual(port, 8000)
  const databasePath = path.join(testCase.dataDir, 'trip_planner.sqlite3')
  assert.equal(fs.existsSync(databasePath), false)
  let electronApp = null
  let managerPage = null
  try {
    electronApp = await launchDesktop(configPath, testCase.userDataDir)
    managerPage = await electronApp.firstWindow()
    await managerPage.waitForFunction(
      () => document.getElementById('status-dot')?.dataset.phase === 'error',
      null,
      { timeout: 30000 },
    )
    const status = await managerPage.evaluate(() => window.tripDesktop.getStatus())
    assert.equal(status.errorCode, 'profile_incomplete')
    const configuration = await managerPage.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(configuration.ok, true)
    assert.equal(configuration.state, 'profile_incomplete')
    assert.equal(configuration.setup_available, false)
    assert.equal(await managerPage.locator('#save-configuration').isDisabled(), false)
    assert.doesNotMatch(await managerPage.locator('#save-configuration').textContent(), /创建本机资料/)
    assert.equal(fs.existsSync(databasePath), false)
    const appInfo = await electronApp.evaluate(({ app }) => ({ pid: process.pid, userData: app.getPath('userData') }))
    assert.equal(path.resolve(appInfo.userData), path.resolve(testCase.userDataDir))
    assertServeChildCount(appInfo.pid, 0, 'missing_database_profile')
    assert.equal(await portConnects(port), false)
    await saveScreenshot(managerPage, 'existing-profile-missing-database.png')

    const appClosed = waitForAppClose(electronApp)
    await managerPage.getByRole('button', { name: '退出并停止服务' }).click()
    await appClosed
    electronApp = null
    await waitForNoOwnedDesktopChildren(appInfo.pid, 'missing_database_after_exit')
    assert.equal(fs.existsSync(databasePath), false)
    recordResult({
      case: 'existing_profile_missing_database',
      outcome: 'passed',
      setupWasForbidden: configuration.setup_available === false,
      serverChildStarted: false,
      databaseRemainedMissing: !fs.existsSync(databasePath),
      isolatedPort: port,
    })
  } finally {
    await closeAppGracefully(electronApp, managerPage)
    if (electronApp) await waitForPortClosed(port).catch(() => {})
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
}

async function runSingleInstance() {
  setStage('single_instance')
  const testCase = makeTempCase()
  const port = await freeLoopbackPort()
  const configPath = writeConfig(testCase, port)
  initializeExistingTempDatabase(testCase.root, testCase.dataDir)
  let firstApp = null
  let duplicateProcess = null
  let managerPage = null
  let origin = null
  let mainPid = null
  try {
    firstApp = await launchDesktop(configPath, testCase.userDataDir)
    managerPage = await firstApp.firstWindow()
    await waitForReady(managerPage)
    const configuration = await managerPage.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(configuration.ok, true)
    const state = await managerPage.evaluate(() => window.tripDesktop.getStatus())
    origin = state.origin
    const appInfo = await firstApp.evaluate(({ app }) => ({
      pid: process.pid,
      userData: app.getPath('userData'),
      hasSingleInstanceLock: app.hasSingleInstanceLock(),
    }))
    mainPid = appInfo.pid
    assert.equal(appInfo.hasSingleInstanceLock, true)
    assert.equal(path.resolve(appInfo.userData), path.resolve(testCase.userDataDir))
    assertServeChildCount(mainPid, 1, 'single_instance_ready')
    await saveScreenshot(managerPage, 'single-instance-manager.png')

    duplicateProcess = spawnDuplicateDesktop(configPath, testCase.userDataDir)
    const duplicateExit = await waitForProcessClose(duplicateProcess)
    assert.equal(duplicateExit.code, 0, `duplicate instance should exit cleanly (signal=${duplicateExit.signal || 'none'})`)
    await waitForNoOwnedDesktopChildren(duplicateProcess.pid, 'duplicate_instance_after_exit')

    assert.equal(firstApp.windows().length, 1)
    assert.equal((await managerPage.evaluate(() => window.tripDesktop.getStatus())).phase, 'ready')
    assertServeChildCount(mainPid, 1, 'single_instance_after_duplicate')
    assert.equal((await getHealth(origin)).body.status, 'healthy')
    recordResult({
      case: 'single_instance',
      outcome: 'passed',
      isolatedPort: port,
      duplicateProcessExitCode: duplicateExit.code,
      mainManagerWindowsAfterDuplicate: firstApp.windows().length,
      ownedServeChildrenAfterDuplicate: serviceChildrenOf(mainPid).length,
      serviceStillHealthy: true,
    })
  } finally {
    if (duplicateProcess && duplicateProcess.exitCode === null && duplicateProcess.signalCode === null) {
      const duplicateChildren = ownedDesktopChildrenOf(duplicateProcess.pid)
      duplicateProcess.kill()
      await waitForProcessClose(duplicateProcess, 10000).catch(() => {})
      for (const child of duplicateChildren) await waitForPidGone(Number(child.pid), 15000).catch(() => {})
      await waitForNoOwnedDesktopChildren(duplicateProcess.pid, 'duplicate_cleanup_after_exit')
    }
    await closeAppGracefully(firstApp, managerPage)
    if (origin) await waitForPortClosed(port).catch(() => {})
    if (mainPid) await waitForNoOwnedDesktopChildren(mainPid, 'single_instance_after_exit')
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
}

async function runFirstProfileSetupAndColdRestart() {
  setStage('api_setup_first_profile')
  const testCase = makeFreshUserCase()
  const fakeProvider = await startFakeModelProvider()
  const setupPort = await freeLoopbackPort()
  assert.notEqual(setupPort, 8000)
  assert.notEqual(setupPort, Number(new URL(fakeProvider.origin).port))
  const configPath = testCase.configPath
  assert.equal(fs.existsSync(configPath), false)
  assert.equal(fs.existsSync(testCase.dataDir), false)

  let firstApp = null
  let firstManager = null
  let firstBusiness = null
  let secondApp = null
  let secondManager = null
  let secondBusiness = null
  let firstChildPid = null
  let secondChildPid = null
  let saveChildPid = null
  let controlLockChild = null
  const businessSessionModes = []
  const recordBusinessSessionMode = (profile, mode) => {
    assert.ok(mode === 'login' || mode === 'session_reused', `unexpected business session mode: ${mode}`)
    businessSessionModes.push({ profile, mode })
    evidence.diagnostics.apiSetupBusinessSessionModes = businessSessionModes.map((entry) => ({ ...entry }))
  }
  try {
    setStage('api_setup_first_launch')
    firstApp = await launchDesktop(configPath, testCase.userDataDir)
    setStage('api_setup_first_manager_window')
    firstManager = await firstApp.firstWindow()
    setStage('api_setup_first_manager_heading')
    await firstManager.getByRole('heading', { name: '行旅计划' }).waitFor()
    setStage('api_setup_first_profile_state')
    await firstManager.waitForFunction(
      () => document.getElementById('configuration-badge')?.dataset.state === 'fresh',
      null,
      { timeout: 30000 },
    )
    setStage('api_setup_first_idle_status')
    await firstManager.waitForFunction(
      () => document.getElementById('status-dot')?.dataset.phase === 'idle',
      null,
      { timeout: 30000 },
    )
    assert.equal(await firstManager.locator('#status-dot').getAttribute('data-phase'), 'idle')
    assert.equal(await firstManager.locator('#save-configuration').isDisabled(), false)
    assert.equal(await firstManager.locator('#enable-screenshot-row').isVisible(), false)
    assert.equal(await firstManager.locator('#enable-screenshot-note').isVisible(), false)
    await saveScreenshot(firstManager, 'api-setup-first-run-wizard.png')

    await firstManager.locator('#llm-model-id').fill('discarded-unsaved-model')
    setStage('api_setup_fresh_unsaved_exit_dialog')
    const closePrompt = firstManager.waitForEvent('dialog', { timeout: 5000 }).then(async (dialog) => {
      const message = dialog.message()
      await dialog.dismiss()
      assert.match(message, /未保存/)
    })
    await firstManager.getByRole('button', { name: '退出并停止服务' }).click()
    await closePrompt
    assert.equal((await firstManager.evaluate(() => window.tripDesktop.getStatus())).phase, 'idle')
    assert.equal(fs.existsSync(configPath), false)
    assert.equal(fs.existsSync(testCase.dataDir), false)
    await firstManager.locator('#discard-configuration').click()
    assert.equal(await firstManager.locator('#llm-model-id').inputValue(), '')

    await firstManager.locator('#service-port').fill(String(setupPort))
    await firstManager.locator('#llm-base-url').fill(fakeProvider.origin)
    await firstManager.locator('#llm-model-id').fill('isolated-planner-v1')
    await firstManager.locator('#llm-api-key').fill(SETUP_LLM_KEY)
    await firstManager.locator('#amap-api-key').fill(SETUP_AMAP_KEY)
    setStage('api_setup_required_fields_click')
    await firstManager.locator('#save-configuration').click()
    setStage('api_setup_required_fields_feedback')
    await firstManager.waitForFunction(
      () => document.getElementById('configuration-message')?.textContent.includes('电脑连接密码'),
      null,
      { timeout: 5000 },
    )
    assert.equal(fs.existsSync(configPath), false)
    assert.equal(fs.existsSync(testCase.dataDir), false)
    await firstManager.locator('#app-access-password').fill(PASSWORD)

    setStage('api_setup_create_profile_window')
    const firstBusinessWindow = waitForNewWindow(firstApp)
    setStage('api_setup_create_profile_click')
    await firstManager.locator('#save-configuration').click()
    setStage('api_setup_create_profile_submitting')
    await firstManager.waitForFunction(
      () => document.getElementById('save-configuration')?.disabled === true,
      null,
      { timeout: 5000 },
    )
    let unexpectedExitPrompt = null
    const observeUnexpectedDialog = (dialog) => {
      unexpectedExitPrompt = dialog.message
      void dialog.dismiss()
    }
    firstManager.on('dialog', observeUnexpectedDialog)
    setStage('api_setup_create_profile_busy_close')
    await firstApp.evaluate(({ BrowserWindow }) => {
      BrowserWindow.getAllWindows()
        .find((window) => window.webContents.getURL().startsWith('trip-manager://app'))
        ?.close()
    })
    setStage('api_setup_create_profile_busy_message')
    await firstManager.waitForFunction(
      () => document.getElementById('configuration-message')?.textContent.includes('请等待操作结果'),
      null,
      { timeout: 5000 },
    )
    assert.equal(firstManager.isClosed(), false)
    assert.equal(unexpectedExitPrompt, null)
    firstManager.off('dialog', observeUnexpectedDialog)
    setStage('api_setup_first_service_ready')
    const firstStatus = await waitForReady(firstManager, 60000, 'api-setup-first-service-timeout.png')
    assert.equal(firstStatus.port, setupPort)
    assert.equal(firstStatus.mobileEnabled, true)
    assert.equal(firstStatus.workerEnabled, true)
    assert.equal(fs.existsSync(configPath), true)
    assert.equal(fs.existsSync(path.join(testCase.dataDir, 'trip_planner.sqlite3')), true)
    assert.equal(path.resolve(testCase.configPath), path.resolve(testCase.userDataDir, 'config', 'desktop.env'))
    assert.equal(await firstManager.locator('#llm-api-key').inputValue(), '')
    assert.equal(await firstManager.locator('#amap-api-key').inputValue(), '')
    assert.equal(await firstManager.locator('#app-access-password').inputValue(), '')
    assert.ok(await portConnects(setupPort))
    const firstHealth = await getHealth(firstStatus.origin)
    assert.equal(firstHealth.body.status, 'healthy')
    assert.equal(firstHealth.body.capabilities.trip_plan_async, true)
    for (const capability of ['audit_enabled', 'restaurant_enabled', 'readiness_enabled', 'ticket_enabled']) {
      assert.equal(firstHealth.body.capabilities[capability], true)
    }
    assert.equal(firstHealth.body.capabilities.hotel_thin_flow_enabled, false)

    setStage('api_setup_first_business_window')
    firstBusiness = await firstBusinessWindow

    const appInfo = await firstApp.evaluate(({ app }) => ({
      pid: process.pid,
      userData: app.getPath('userData'),
      hasSingleInstanceLock: app.hasSingleInstanceLock(),
    }))
    assert.equal(path.resolve(appInfo.userData), path.resolve(testCase.userDataDir))
    assert.equal(appInfo.hasSingleInstanceLock, true)
    const firstChildren = assertServeChildCount(appInfo.pid, 1, 'first_profile_ready')
    assert.equal(firstChildren.length, 1)
    assert.match(firstChildren[0].CommandLine, /desktop_entry\.py.*serve/i)
    assert.ok(firstChildren[0].CommandLine.toLowerCase().includes(configPath.toLowerCase()))
    firstChildPid = Number(firstChildren[0].pid)

    setStage('api_setup_first_business_domcontentloaded')
    await firstBusiness.waitForLoadState('domcontentloaded')
    assert.equal(new URL(firstBusiness.url()).origin, firstStatus.origin)
    assert.equal(await firstBusiness.evaluate(() => typeof window.tripDesktop), 'undefined')
    const initialBusinessRequests = []
    firstBusiness.on('request', (request) => {
      try {
        const requestUrl = new URL(request.url())
        if (requestUrl.origin !== firstStatus.origin) initialBusinessRequests.push(requestUrl.origin)
      } catch {
        initialBusinessRequests.push('invalid-url')
      }
    })
    setStage('api_setup_first_business_login_heading')
    await firstBusiness.getByRole('heading', { name: '访问旅行助手' }).waitFor()
    await firstBusiness.locator('input[type="password"]').fill(PASSWORD)
    setStage('api_setup_first_business_login_submit')
    await firstBusiness.locator('form button[type="submit"]').first().click()
    setStage('api_setup_first_business_logged_in')
    await firstBusiness.getByText('新建旅程', { exact: true }).waitFor({ timeout: 20000 })
    recordBusinessSessionMode('fresh_profile', 'login')

    assert.equal(fakeProvider.requestCount, 0)
    setStage('api_setup_first_normal_exit')
    const firstClose = waitForAppClose(firstApp)
    await firstManager.getByRole('button', { name: '退出并停止服务' }).click()
    await firstClose
    firstApp = null
    setStage('api_setup_first_port_closed')
    await waitForPortClosed(setupPort)
    assert.equal(processByPid(firstChildPid).length, 0)
    await waitForNoOwnedDesktopChildren(appInfo.pid, 'first_profile_after_exit')

    // Seed only while the profile's Worker is stopped; the fixture cancels its
    // jobs through the repository's normal path before the next Worker starts.
    const baseline = runQaFixture(testCase.root, ['seed', '--data-dir', testCase.dataDir])
    assert.equal(baseline.integrity, 'ok')
    assert.equal(baseline.foreign_key_violations, 0)
    assert.equal(baseline.active_job_count, 0)
    assert.equal(baseline.trip_city, '杭州')

    setStage('api_setup_existing_profile_port_selection')
    const nextPort = await freeLoopbackPort()
    assert.notEqual(nextPort, 8000)
    assert.notEqual(nextPort, setupPort)
    setStage('api_setup_existing_profile_launch')
    secondApp = await launchDesktop(configPath, testCase.userDataDir)
    setStage('api_setup_existing_profile_manager_window')
    secondManager = await secondApp.firstWindow()
    setStage('api_setup_existing_profile_ready')
    const saveStatus = await waitForReady(secondManager, 60000, 'api-setup-existing-profile-timeout.png')
    assert.equal(saveStatus.port, setupPort)
    assert.equal(saveStatus.workerEnabled, true)
    const saveHealth = await getHealth(saveStatus.origin)
    assert.equal(saveHealth.body.status, 'healthy')
    assert.equal(saveHealth.body.capabilities.trip_plan_async, true)
    const existingConfiguration = await secondManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(existingConfiguration.ok, true)
    assert.equal(existingConfiguration.configuration.values.llm_model_id, 'isolated-planner-v1')
    assert.equal(await secondManager.locator('#discard-configuration').isDisabled(), true)
    setStage('api_setup_existing_profile_open_workspace')
    const saveBusinessWindow = waitForNewWindow(secondApp)
    await secondManager.getByRole('button', { name: '打开规划工作台' }).click()
    setStage('api_setup_existing_profile_business_window')
    secondBusiness = await saveBusinessWindow
    const saveExternalBusinessRequests = []
    secondBusiness.on('request', (request) => {
      try {
        const requestUrl = new URL(request.url())
        if (requestUrl.origin !== saveStatus.origin) saveExternalBusinessRequests.push(requestUrl.origin)
      } catch {
        saveExternalBusinessRequests.push('invalid-url')
      }
    })
    await authenticateAndVerifyBusinessSession(
      secondBusiness,
      PASSWORD,
      'api_setup_existing_profile_business',
      (mode) => recordBusinessSessionMode('existing_profile', mode),
    )
    const saveAppInfo = await secondApp.evaluate(({ app }) => ({ pid: process.pid, userData: app.getPath('userData') }))
    assert.equal(path.resolve(saveAppInfo.userData), path.resolve(testCase.userDataDir))
    const saveChildren = assertServeChildCount(saveAppInfo.pid, 1, 'existing_profile_save_ready')
    assert.equal(saveChildren.length, 1)
    saveChildPid = Number(saveChildren[0].pid)

    setStage('api_setup_busy_save_close')
    const lockFixture = await holdControlLock(testCase.root, testCase.userDataDir)
    controlLockChild = lockFixture.child
    let unexpectedBusyExitPrompt = null
    const observeBusyDialog = (dialog) => {
      unexpectedBusyExitPrompt = dialog.message
      void dialog.dismiss()
    }
    secondManager.on('dialog', observeBusyDialog)
    await secondManager.locator('#service-port').fill(String(nextPort))
    await secondManager.locator('#llm-model-id').fill('busy-save-must-not-finish')
    setStage('api_setup_busy_save_click')
    await secondManager.locator('#save-configuration').click()
    setStage('api_setup_busy_save_submitting')
    await secondManager.waitForFunction(
      () => document.getElementById('save-configuration')?.disabled === true,
      null,
      { timeout: 5000 },
    )
    await secondApp.evaluate(({ BrowserWindow }) => {
      BrowserWindow.getAllWindows()
        .find((window) => window.webContents.getURL().startsWith('trip-manager://app'))
        ?.close()
    })
    setStage('api_setup_busy_save_close_message')
    await secondManager.waitForFunction(
      () => document.getElementById('configuration-message')?.textContent.includes('请等待操作结果'),
      null,
      { timeout: 5000 },
    )
    assert.equal(secondManager.isClosed(), false)
    assert.equal(unexpectedBusyExitPrompt, null)
    setStage('api_setup_busy_save_lock_release_message')
    await secondManager.waitForFunction(
      () => document.getElementById('configuration-message')?.textContent.includes('另一个本机配置操作'),
      null,
      { timeout: 10000 },
    )
    setStage('api_setup_busy_control_child_exit')
    const lockExit = await waitForProcessClose(lockFixture.child, 10000)
    assert.equal(lockExit.code, 0)
    controlLockChild = null
    secondManager.off('dialog', observeBusyDialog)
    const afterBusySave = await secondManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(afterBusySave.ok, true)
    assert.equal(afterBusySave.configuration.values.port, setupPort)
    assert.equal(afterBusySave.configuration.values.llm_model_id, 'isolated-planner-v1')
    await secondManager.locator('#discard-configuration').click()

    setStage('api_setup_save_next_start_submit')
    await secondManager.locator('#service-port').fill(String(nextPort))
    await secondManager.locator('#llm-model-id').fill('isolated-planner-v2')
    await secondManager.locator('#llm-api-key').fill(ROTATED_LLM_KEY)
    setStage('api_setup_save_next_start_click')
    await secondManager.locator('#save-configuration').click()
    setStage('api_setup_save_next_start_result')
    await secondManager.waitForFunction(
      () => document.getElementById('configuration-message')?.textContent.includes('下次启动生效'),
      null,
      { timeout: 15000 },
    )
    const savedConfig = await secondManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(savedConfig.ok, true)
    assert.equal(savedConfig.configuration.values.port, nextPort)
    assert.equal(savedConfig.configuration.values.llm_model_id, 'isolated-planner-v2')
    assert.equal(savedConfig.configuration.secret_present.llm_api_key, true)
    assert.equal(savedConfig.configuration.capabilities.knowledge_worker_enabled, false)
    assert.equal(savedConfig.configuration.capabilities.hotel_list_enabled, false)
    assert.equal(JSON.stringify(savedConfig).includes(ROTATED_LLM_KEY), false)
    assert.equal(await secondManager.locator('#llm-api-key').inputValue(), '')
    assert.equal(await secondManager.locator('#discard-configuration').isDisabled(), true)

    await secondManager.locator('#extraction-base-url').fill(fakeProvider.origin)
    await secondManager.locator('#extraction-model-id').fill('isolated-extractor')
    await secondManager.locator('#extraction-api-key').fill(SETUP_EXTRACTION_KEY)
    await secondManager.locator('#ocr-base-url').fill(fakeProvider.origin)
    await secondManager.locator('#ocr-model-id').fill('isolated-ocr')
    await secondManager.locator('#ocr-api-key').fill(SETUP_OCR_KEY)
    setStage('api_setup_screenshot_enable_checkbox')
    assert.equal(await secondManager.locator('#enable-screenshot-features').isEnabled(), true)
    await secondManager.locator('#enable-screenshot-features').check()
    setStage('api_setup_screenshot_enable_click')
    await secondManager.locator('#save-configuration').click()
    setStage('api_setup_screenshot_enable_result')
    await secondManager.waitForFunction(
      () => document.getElementById('configuration-message')?.textContent.includes('下次启动生效'),
      null,
      { timeout: 15000 },
    )
    const enabledConfig = await secondManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(enabledConfig.ok, true)
    assert.equal(enabledConfig.configuration.capabilities.knowledge_worker_enabled, true)
    assert.equal(enabledConfig.configuration.capabilities.knowledge_image_upload_enabled, true)
    assert.equal(enabledConfig.configuration.capabilities.hotel_enabled, true)
    assert.equal(enabledConfig.configuration.capabilities.hotel_image_upload_enabled, true)
    assert.equal(enabledConfig.configuration.capabilities.hotel_list_enabled, true)
    assert.equal(enabledConfig.configuration.capabilities.hotel_thin_flow_enabled, true)
    assert.equal(await secondManager.locator('#enable-screenshot-features').isChecked(), false)
    assert.equal(await secondManager.locator('#enable-screenshot-row').isVisible(), false)
    assert.equal(await secondManager.locator('#enable-screenshot-note').isVisible(), false)
    assert.equal(await secondManager.locator('#discard-configuration').isDisabled(), true)
    for (const secret of [
      ROTATED_LLM_KEY,
      SETUP_EXTRACTION_KEY,
      SETUP_OCR_KEY,
    ]) {
      assert.equal(JSON.stringify(enabledConfig).includes(secret), false)
    }

    const stillRunning = await secondManager.evaluate(() => window.tripDesktop.getStatus())
    assert.equal(stillRunning.phase, 'ready')
    assert.equal(stillRunning.port, setupPort, 'saving settings must not hot-restart the active backend')
    assert.equal((await getHealth(saveStatus.origin)).body.status, 'healthy')
    assert.equal(await portConnects(nextPort), false)
    assert.equal(fakeProvider.requestCount, 0)
    assert.deepEqual(initialBusinessRequests, [])
    assert.deepEqual(saveExternalBusinessRequests, [])

    setStage('api_setup_app_quit_dirty_guard')
    await secondManager.locator('#llm-model-id').fill('unsaved-app-quit-must-not-stop-service')
    assert.equal(await secondManager.locator('#discard-configuration').isDisabled(), false)
    const quitPrompt = secondManager.waitForEvent('dialog', { timeout: 5000 }).then(async (dialog) => {
      const message = dialog.message()
      await dialog.dismiss()
      return message
    })
    setStage('api_setup_app_quit_dirty_prompt')
    await secondApp.evaluate(({ app }) => app.quit())
    assert.match(await quitPrompt, /未保存/)
    assert.equal(secondManager.isClosed(), false)
    assert.equal((await secondManager.evaluate(() => window.tripDesktop.getStatus())).phase, 'ready')
    assert.equal((await secondManager.evaluate(() => window.tripDesktop.getStatus())).port, setupPort)
    assert.equal((await getHealth(saveStatus.origin)).body.status, 'healthy')
    assertServeChildCount(saveAppInfo.pid, 1, 'app_quit_dirty_dismiss_keeps_service')
    const persistedBeforeDiscard = await secondManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(persistedBeforeDiscard.configuration.values.llm_model_id, 'isolated-planner-v2')

    await secondManager.locator('#discard-configuration').click()
    assert.equal(await secondManager.locator('#llm-model-id').inputValue(), 'isolated-planner-v2')
    assert.equal(await secondManager.locator('#discard-configuration').isDisabled(), true)
    assert.equal((await getHealth(saveStatus.origin)).body.status, 'healthy')
    assertServeChildCount(saveAppInfo.pid, 1, 'app_quit_dirty_discard_clean')

    setStage('api_setup_existing_profile_normal_exit')
    const saveClose = waitForAppClose(secondApp)
    await secondManager.getByRole('button', { name: '退出并停止服务' }).click()
    await saveClose
    secondApp = null
    secondManager = null
    secondBusiness = null
    await waitForPortClosed(setupPort)
    assert.equal(processByPid(saveChildPid).length, 0)
    await waitForNoOwnedDesktopChildren(saveAppInfo.pid, 'existing_profile_save_after_exit')

    setStage('api_setup_cold_restart_launch')
    secondApp = await launchDesktop(configPath, testCase.userDataDir)
    setStage('api_setup_cold_restart_manager_window')
    secondManager = await secondApp.firstWindow()
    setStage('api_setup_cold_restart_ready')
    const secondStatus = await waitForReady(secondManager, 60000, 'api-setup-restart-timeout.png')
    assert.equal(secondStatus.port, nextPort)
    assert.equal(await portConnects(setupPort), false)
    const coldHealth = await getHealth(secondStatus.origin)
    assert.equal(coldHealth.body.status, 'healthy')
    const publicHealthCapabilities = [
      'audit_enabled',
      'restaurant_enabled',
      'ticket_enabled',
      'readiness_enabled',
      'hotel_thin_flow_enabled',
      'trip_plan_async',
    ]
    assert.deepEqual(Object.keys(coldHealth.body.capabilities).sort(), publicHealthCapabilities.slice().sort())
    for (const capability of [
      'audit_enabled',
      'restaurant_enabled',
      'ticket_enabled',
      'readiness_enabled',
      'hotel_thin_flow_enabled',
      'trip_plan_async',
    ]) {
      assert.equal(coldHealth.body.capabilities[capability], true, `cold restart must enable ${capability}`)
    }
    const coldConfig = await secondManager.evaluate(() => window.tripDesktop.readConfiguration())
    assert.equal(coldConfig.ok, true)
    assert.equal(coldConfig.configuration.values.port, nextPort)
    assert.equal(coldConfig.configuration.values.llm_model_id, 'isolated-planner-v2')
    assert.equal(coldConfig.configuration.secret_present.llm_api_key, true)
    for (const capability of [
      'knowledge_worker_enabled',
      'knowledge_image_upload_enabled',
      'hotel_enabled',
      'hotel_image_upload_enabled',
      'hotel_list_enabled',
      'hotel_thin_flow_enabled',
    ]) {
      assert.equal(coldConfig.configuration.capabilities[capability], true, `cold configuration must enable ${capability}`)
    }
    assert.equal(await secondManager.locator('#enable-screenshot-row').isVisible(), false)
    assert.equal(await secondManager.locator('#enable-screenshot-note').isVisible(), false)
    assert.equal(JSON.stringify(coldConfig).includes(ROTATED_LLM_KEY), false)
    assert.equal(await secondManager.locator('#discard-configuration').isDisabled(), true)

    setStage('api_setup_cold_restart_open_workspace')
    const coldBusinessWindow = waitForNewWindow(secondApp)
    await secondManager.getByRole('button', { name: '打开规划工作台' }).click()
    setStage('api_setup_cold_restart_business_window')
    secondBusiness = await coldBusinessWindow
    await authenticateAndVerifyBusinessSession(
      secondBusiness,
      PASSWORD,
      'api_setup_cold_restart_business',
      (mode) => recordBusinessSessionMode('cold_restart', mode),
    )

    const persisted = runQaFixture(testCase.root, [
      'inspect', '--data-dir', testCase.dataDir,
      '--trip-id', baseline.trip_id,
      '--text-item-id', baseline.text_item_id,
      '--image-item-id', baseline.image_item_id,
      '--image-sha256', baseline.image_sha256,
    ])
    assert.equal(persisted.server_identity, baseline.server_identity)
    assert.equal(persisted.domain_sha256, baseline.domain_sha256)
    assert.equal(persisted.trip_city, baseline.trip_city)
    assert.equal(persisted.image_sha256, baseline.image_sha256)
    assert.equal(persisted.active_job_count, 0)
    assert.equal(fakeProvider.requestCount, 0)

    const secondInfo = await secondApp.evaluate(({ app }) => ({ pid: process.pid, userData: app.getPath('userData') }))
    assert.equal(path.resolve(secondInfo.userData), path.resolve(testCase.userDataDir))
    const secondChildren = assertServeChildCount(secondInfo.pid, 1, 'cold_restart_ready')
    assert.equal(secondChildren.length, 1)
    secondChildPid = Number(secondChildren[0].pid)
    await saveScreenshot(secondManager, 'api-setup-restarted-ready.png')
    await saveScreenshot(secondBusiness, 'api-setup-restarted-home.png')

    setStage('api_setup_cold_restart_normal_exit')
    const secondClose = waitForAppClose(secondApp)
    await secondManager.getByRole('button', { name: '退出并停止服务' }).click()
    await secondClose
    secondApp = null
    await waitForPortClosed(nextPort)
    assert.equal(processByPid(secondChildPid).length, 0)
    await waitForNoOwnedDesktopChildren(secondInfo.pid, 'cold_restart_after_exit')
    recordResult({
      case: 'first_profile_setup_save_and_cold_restart',
      outcome: 'passed',
      temporaryUserDataConfig: true,
      non8000Ports: [setupPort, nextPort],
      actualDatabaseCreated: true,
      actualIdentityPreserved: persisted.server_identity === baseline.server_identity,
      sampleTripAndImagePreserved: persisted.domain_sha256 === baseline.domain_sha256
        && persisted.image_sha256 === baseline.image_sha256,
      activeBackendPortStayedOldUntilExit: true,
      coldRestartLoadedNewPort: secondStatus.port === nextPort,
      appQuitDismissAfterEditPreservedServiceUntilDiscard: true,
      businessSessionModes: businessSessionModes.map((entry) => ({ ...entry })),
      workerProviderJobs: persisted.active_job_count,
      fakeProviderRequests: fakeProvider.requestCount,
      providerParametersWereFake: true,
      externalBusinessPageRequests: initialBusinessRequests.length + saveExternalBusinessRequests.length,
      ownedChildrenExited: true,
    })
  } catch (error) {
    evidence.diagnostics.firstProfileSetupFailure = {
      stage: evidence.currentStage,
      ...await captureFirstProfileFailure(secondManager || firstManager, testCase),
    }
    throw error
  } finally {
    await closeAppGracefully(firstApp, firstManager)
    await closeAppGracefully(secondApp, secondManager)
    if (firstChildPid) await waitForPidGone(firstChildPid, 15000).catch(() => {})
    if (secondChildPid) await waitForPidGone(secondChildPid, 15000).catch(() => {})
    if (saveChildPid) await waitForPidGone(saveChildPid, 15000).catch(() => {})
    if (controlLockChild && controlLockChild.exitCode === null && controlLockChild.signalCode === null) {
      controlLockChild.kill()
      await waitForProcessClose(controlLockChild, 10000).catch(() => {})
    }
    if (fakeProvider.server.listening) await new Promise((resolve) => fakeProvider.server.close(resolve))
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
}

async function main() {
  try {
    assertTestRuntime()
    await runOwnedServiceAndWorkbench()
    await runPortConflict()
    await runExistingProfileMissingDatabase()
    await runSingleInstance()
    await runFirstProfileSetupAndColdRestart()
    evidence.outcome = 'passed'
  } catch (error) {
    evidence.outcome = 'failed'
    evidence.failure = { stage: evidence.currentStage, ...safeErrorSummary(error) }
    process.exitCode = 1
  } finally {
    evidence.finishedAt = new Date().toISOString()
    fs.writeFileSync(EVIDENCE_REPORT, `${JSON.stringify(evidence, null, 2)}\n`, 'utf8')
    console.log(`Evidence directory: ${EVIDENCE_DIR}`)
    console.log(`Evidence report: ${EVIDENCE_REPORT}`)
    console.log(`Electron D0 outcome: ${evidence.outcome}`)
  }
}

void main()
