const { app, BrowserWindow, ipcMain, protocol, session } = require('electron')
const fs = require('node:fs/promises')
const path = require('node:path')

const { BackendManager, BackendManagerError } = require('./backend-manager')
const {
  ConfigurationManager,
  ConfigurationManagerError,
  CONTROL_PROTOCOL_VERSION,
  extractConfigurationIpcPayload,
} = require('./configuration-manager')
const {
  DeploymentPathError,
  createPackagedLaunchSpec,
  resolvePackagedPaths,
  validatePackagedInspection,
  validatePackagedResources,
  validatePackagedStaticResources,
} = require('./deployment-paths')
const { resolveManagerAsset } = require('./manager-assets')
const { createWorkspaceOpener } = require('./workspace-window')
const {
  SourcePathError,
  parseConfigArg,
  parseUserDataDirArg,
  resolveSourcePaths,
} = require('./source-paths')
const {
  businessWebPreferences,
  isAllowedNavigation,
  isTrustedManagerIpc,
  managerWebPreferences,
  safeProtocolCsp,
} = require('./security')

const MANAGER_SCHEME = 'trip-manager'
const MANAGER_HOST = 'app'
const MANAGER_ORIGIN = `${MANAGER_SCHEME}://${MANAGER_HOST}`
const MANAGER_URL = `${MANAGER_ORIGIN}/`
const PROJECT_ROOT = path.resolve(__dirname, '..', '..')
const MANAGER_ASSET_DIR = path.resolve(__dirname, '..', 'manager')
const APP_ICON_PATH = path.join(__dirname, '..', 'assets', 'trip-planner.ico')

let startupFailure = null
try {
  const userDataDir = parseUserDataDirArg(process.argv)
  if (userDataDir) app.setPath('userData', userDataDir)
} catch (error) {
  startupFailure = safeFailure(
    error instanceof SourcePathError || error instanceof DeploymentPathError
      ? error.code
      : 'user_data_path_invalid',
  )
}

protocol.registerSchemesAsPrivileged([{
  scheme: MANAGER_SCHEME,
  privileges: {
    standard: true,
    secure: true,
    supportFetchAPI: true,
    codeCache: true,
  },
}])

app.setName('行旅计划')

let managerWindow = null
let backendManager = null
let configurationManager = null
let managerWindowLoaded = false
let sourceLaunchDefaults = null
let sourceConfigPath = null
let packagedUnresolvedProfile = null
let quitAllowed = false
let quitPromise = null
let managerAssetsRegistered = false
let hostOperationQueue = Promise.resolve()
let configurationOperationCount = 0
const workspaceOpener = createWorkspaceOpener({
  getStatus: () => backendManager && backendManager.status,
  isAllowedNavigation,
  createWindow: (origin) => {
    const window = new BrowserWindow({
      title: '行旅计划',
      icon: APP_ICON_PATH,
      width: 1280,
      height: 860,
      minWidth: 900,
      minHeight: 640,
      show: false,
      autoHideMenuBar: true,
      backgroundColor: '#f4f1e9',
      webPreferences: businessWebPreferences(),
    })
    configureNavigation(window.webContents, origin)
    return window
  },
})
const INITIAL_STATUS = Object.freeze({
  phase: 'inspecting',
  stage: null,
  errorCode: null,
  host: null,
  port: null,
  origin: null,
  appEnv: null,
  appVersion: null,
  dataDir: null,
  frontendDist: null,
  configExists: null,
  llmConfigured: null,
  amapConfigured: null,
  mobileEnabled: null,
  workerEnabled: null,
})

const gotSingleInstanceLock = app.requestSingleInstanceLock()
if (!gotSingleInstanceLock) {
  app.quit()
} else {
  app.on('second-instance', () => {
    if (!managerWindow || managerWindow.isDestroyed()) return
    if (managerWindow.isMinimized()) managerWindow.restore()
    managerWindow.show()
    managerWindow.focus()
  })
}

function safeFailure(code) {
  return Object.freeze({
    phase: 'error',
    stage: 'source',
    errorCode: typeof code === 'string' ? code : 'source_mode_unavailable',
    host: null,
    port: null,
    origin: null,
    appEnv: null,
    appVersion: null,
    dataDir: null,
    frontendDist: null,
    configExists: null,
    llmConfigured: null,
    amapConfigured: null,
    mobileEnabled: null,
    workerEnabled: null,
  })
}

function currentStatus() {
  return backendManager ? backendManager.status : { ...(startupFailure || INITIAL_STATUS) }
}

function publishStatus(status = currentStatus()) {
  if (managerWindow && !managerWindow.isDestroyed()) {
    managerWindow.webContents.send('desktop:status', status)
  }
}

function requireTrustedManager(event) {
  if (!managerWindow || managerWindow.isDestroyed()) throw new Error('manager_unavailable')
  const contents = managerWindow.webContents
  if (!isTrustedManagerIpc(event, {
    managerContents: contents,
    managerOrigin: MANAGER_ORIGIN,
    mainFrame: contents.mainFrame,
  })) {
    throw new Error('unauthorized')
  }
}

function serializeHostOperation(operation) {
  const result = hostOperationQueue.then(operation, operation)
  hostOperationQueue = result.then(() => undefined, () => undefined)
  return result
}

function createBackendManager() {
  if (backendManager) return backendManager
  if (app.isPackaged) {
    if (!packagedUnresolvedProfile) throw new DeploymentPathError('packaged_profile_invalid')
    const packagedProfile = validatePackagedResources(packagedUnresolvedProfile)
    const launchSpec = createPackagedLaunchSpec(
      packagedProfile,
      (inspection) => validatePackagedInspection(packagedProfile, inspection),
    )
    backendManager = new BackendManager(launchSpec)
  } else {
    if (!sourceLaunchDefaults || !sourceConfigPath) throw new SourcePathError('source_mode_unavailable')
    backendManager = new BackendManager({
      ...sourceLaunchDefaults,
      configPath: sourceConfigPath,
    })
  }
  backendManager.on('status', publishStatus)
  return backendManager
}

function startupStatus(phase, errorCode = null) {
  return Object.freeze({
    ...INITIAL_STATUS,
    phase,
    errorCode,
  })
}

async function startBackendNow() {
  if (configurationManager) {
    let profileStatus
    try {
      profileStatus = await configurationManager.run({
        protocol: CONTROL_PROTOCOL_VERSION,
        operation: 'status',
      })
    } catch (error) {
      const code = error instanceof ConfigurationManagerError ? error.code : 'control_failed'
      startupFailure = safeFailure(code)
      publishStatus(startupFailure)
      return currentStatus()
    }
    if (!profileStatus.ok) {
      startupFailure = safeFailure(profileStatus.code)
      publishStatus(startupFailure)
      return currentStatus()
    }
    if (profileStatus.state === 'fresh' || profileStatus.state === 'setup_unavailable') {
      startupFailure = startupStatus('idle')
      publishStatus(startupFailure)
      return currentStatus()
    }
    if (profileStatus.state === 'setup_incomplete') {
      startupFailure = safeFailure('setup_incomplete')
      publishStatus(startupFailure)
      return currentStatus()
    }
    if (profileStatus.state === 'profile_incomplete' || profileStatus.state === 'existing_incomplete') {
      startupFailure = safeFailure('profile_incomplete')
      publishStatus(startupFailure)
      return currentStatus()
    }
  }
  return createBackendManager().start()
}

function clearSecretPayload(payload) {
  if (!payload || typeof payload !== 'object' || !payload.secrets || typeof payload.secrets !== 'object') return
  for (const action of Object.values(payload.secrets)) {
    if (action && typeof action === 'object' && typeof action.value === 'string') action.value = ''
  }
}

function configurationFailure(operation, errorCode) {
  const code = typeof errorCode === 'string' && /^[a-z0-9_]{1,64}$/.test(errorCode)
    ? errorCode
    : 'control_failed'
  return {
    protocol: CONTROL_PROTOCOL_VERSION,
    type: 'desktop_configuration_result',
    ok: false,
    operation,
    code,
  }
}

async function runConfigurationOperation(operation, payload = {}) {
  const request = {
    ...(payload && typeof payload === 'object' && !Array.isArray(payload) ? payload : {}),
    protocol: CONTROL_PROTOCOL_VERSION,
    operation,
  }
  let counted = false
  try {
    if (!configurationManager) return configurationFailure(operation, 'control_unavailable')
    if (quitAllowed || quitPromise) return configurationFailure(operation, 'control_unavailable')
    configurationOperationCount += 1
    counted = true
    return await serializeHostOperation(async () => {
      const result = await configurationManager.run(request)
      if (result.ok && operation === 'setup') {
        try {
          await startBackendNow()
        } catch (error) {
          const code = error instanceof BackendManagerError || error instanceof DeploymentPathError
            || error instanceof SourcePathError ? error.code : 'startup_failed'
          startupFailure = safeFailure(code)
          publishStatus(startupFailure)
        }
      }
      return result
    })
  } catch (error) {
    const code = error instanceof ConfigurationManagerError ? error.code : 'control_failed'
    return configurationFailure(operation, code)
  } finally {
    if (counted) configurationOperationCount -= 1
    clearSecretPayload(payload)
    clearSecretPayload(request)
  }
}

function configureNavigation(contents, origin) {
  contents.setWindowOpenHandler(() => ({ action: 'deny' }))
  contents.on('will-navigate', (event, target) => {
    if (!isAllowedNavigation(target, origin)) event.preventDefault()
  })
  contents.on('will-redirect', (event, target) => {
    if (!isAllowedNavigation(target, origin)) event.preventDefault()
  })
  contents.on('will-attach-webview', (event) => event.preventDefault())
}

function registerManagerAssets() {
  if (managerAssetsRegistered) return
  managerAssetsRegistered = true
  protocol.handle(MANAGER_SCHEME, async (request) => {
    let url
    try {
      url = new URL(request.url)
    } catch {
      return new Response('Not Found', { status: 404 })
    }
    const asset = resolveManagerAsset(url.pathname, {
      managerDir: MANAGER_ASSET_DIR,
      sourceDir: __dirname,
    })
    if (url.host !== MANAGER_HOST || !asset) {
      return new Response('Not Found', { status: 404 })
    }
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      return new Response('', { status: 405, headers: { Allow: 'GET, HEAD' } })
    }
    let body
    try {
      body = await fs.readFile(asset.filePath)
    } catch {
      return new Response('Not Found', { status: 404 })
    }
    const headers = {
      'Content-Type': asset.contentType,
      'Content-Security-Policy': safeProtocolCsp(),
      'X-Content-Type-Options': 'nosniff',
      'Cache-Control': 'no-store',
    }
    return new Response(request.method === 'HEAD' ? null : body, { status: 200, headers })
  })
}

function installManagerIpc() {
  ipcMain.handle('desktop:get-status', (event) => {
    requireTrustedManager(event)
    return currentStatus()
  })
  ipcMain.handle('desktop:configuration-read', (event, ...args) => {
    requireTrustedManager(event)
    try {
      extractConfigurationIpcPayload('read', args)
    } catch {
      for (const argument of args) clearSecretPayload(argument)
      return configurationFailure('read', 'invalid_request')
    }
    return runConfigurationOperation('read')
  })
  ipcMain.handle('desktop:configuration-save', (event, ...args) => {
    requireTrustedManager(event)
    let payload
    try {
      payload = extractConfigurationIpcPayload('save', args)
    } catch {
      for (const argument of args) clearSecretPayload(argument)
      return configurationFailure('save', 'invalid_request')
    }
    return runConfigurationOperation('save', payload)
  })
  ipcMain.handle('desktop:configuration-setup', (event, ...args) => {
    requireTrustedManager(event)
    let payload
    try {
      payload = extractConfigurationIpcPayload('setup', args)
    } catch {
      for (const argument of args) clearSecretPayload(argument)
      return configurationFailure('setup', 'invalid_request')
    }
    return runConfigurationOperation('setup', payload)
  })
  ipcMain.handle('desktop:open-workspace', (event) => {
    requireTrustedManager(event)
    return openWorkspace()
  })
  ipcMain.handle('desktop:exit', (event) => {
    requireTrustedManager(event)
    if (configurationOperationCount > 0) return { accepted: false, reason: 'configuration_busy' }
    void requestQuit()
    return { accepted: true }
  })
}

function createManagerWindow() {
  if (managerWindow && !managerWindow.isDestroyed()) {
    if (managerWindow.isMinimized()) managerWindow.restore()
    managerWindow.show()
    managerWindow.focus()
    return managerWindow
  }
  managerWindow = new BrowserWindow({
    title: '行旅计划',
    icon: APP_ICON_PATH,
    width: 600,
    height: 520,
    minWidth: 500,
    minHeight: 440,
    show: false,
    autoHideMenuBar: true,
    backgroundColor: '#f4f1e9',
    webPreferences: managerWebPreferences(path.join(__dirname, 'preload.js')),
  })
  configureNavigation(managerWindow.webContents, MANAGER_ORIGIN)
  managerWindow.webContents.on('did-finish-load', () => publishStatus())
  managerWindow.webContents.once('did-finish-load', () => { managerWindowLoaded = true })
  managerWindow.once('ready-to-show', () => managerWindow && managerWindow.show())
  managerWindow.on('close', (event) => {
    if (quitAllowed) return
    event.preventDefault()
    requestManagerClose()
  })
  managerWindow.on('closed', () => {
    managerWindow = null
    managerWindowLoaded = false
  })
  void managerWindow.loadURL(MANAGER_URL).catch(() => {
    startupFailure = safeFailure('manager_page_failed')
    publishStatus(startupFailure)
  })
  return managerWindow
}

function openWorkspace() {
  return workspaceOpener.open()
}

function requestManagerClose() {
  if (managerWindowLoaded && managerWindow && !managerWindow.isDestroyed()) {
    managerWindow.webContents.send('desktop:request-close')
  } else {
    // Before the manager is usable there can be no unsaved form state to confirm.
    // Keep the existing startup-cancel path for an owned child already launching.
    void requestQuit()
  }
}

async function requestQuit() {
  if (quitAllowed) return true
  if (quitPromise) return quitPromise
  if (configurationOperationCount > 0) return false
  quitPromise = (async () => {
    if (backendManager) {
      try {
        const phase = backendManager.status.phase
        if (phase === 'inspecting' || phase === 'starting') {
          // Preserve the existing ability to cancel our own in-progress startup;
          // the serialized startup will settle before any configuration write.
          await backendManager.stop()
        } else {
          await serializeHostOperation(() => backendManager.stop())
        }
      } catch {
        // A failed stop remains visible in the manager. Never force-kill a live child.
      }
    }
    if (backendManager && backendManager.isProcessActive) {
      quitPromise = null
      return false
    }
    quitAllowed = true
    app.quit()
    return true
  })().finally(() => {
    if (!quitAllowed) quitPromise = null
  })
  return quitPromise
}

app.on('before-quit', (event) => {
  if (quitAllowed) return
  event.preventDefault()
  requestManagerClose()
})

if (gotSingleInstanceLock) {
  app.whenReady().then(async () => {
    registerManagerAssets()
    installManagerIpc()
    session.defaultSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false))
    session.defaultSession.setPermissionCheckHandler(() => false)
    session.defaultSession.on('will-download', (event, item) => item.cancel())
    createManagerWindow()

    if (startupFailure) {
      publishStatus(startupFailure)
      return
    }

    try {
      if (app.isPackaged) {
        const unresolvedProfile = resolvePackagedPaths({
          resourcesPath: process.resourcesPath,
          userDataPath: app.getPath('userData'),
          argv: process.argv,
        })
        const staticProfile = validatePackagedStaticResources(unresolvedProfile)
        packagedUnresolvedProfile = unresolvedProfile
        configurationManager = new ConfigurationManager({
          commandPath: staticProfile.backendExecutable,
          commandPrefixArgs: [],
          workingDirectory: staticProfile.installRoot,
          environmentMode: 'packaged',
          configPath: staticProfile.configPath,
          userDataPath: staticProfile.userDataPath,
          frontendDist: staticProfile.frontendDist,
          packagedRoot: staticProfile.installRoot,
        })
      } else {
        sourceLaunchDefaults = resolveSourcePaths({ projectRoot: PROJECT_ROOT })
        sourceConfigPath = parseConfigArg(process.argv, sourceLaunchDefaults.configPath)
        configurationManager = new ConfigurationManager({
          commandPath: sourceLaunchDefaults.pythonPath,
          commandPrefixArgs: [sourceLaunchDefaults.entryPath],
          workingDirectory: sourceLaunchDefaults.projectRoot,
          environmentMode: 'source',
          configPath: sourceConfigPath,
          userDataPath: app.getPath('userData'),
          frontendDist: path.resolve(PROJECT_ROOT, 'frontend', 'dist'),
          pythonPath: sourceLaunchDefaults.pythonPath,
          sitePackagesPath: sourceLaunchDefaults.sitePackagesPath,
          venvScriptsPath: sourceLaunchDefaults.venvScriptsPath,
        })
      }
      await serializeHostOperation(() => startBackendNow())
    } catch (error) {
      if (backendManager) {
        publishStatus(backendManager.status)
      } else {
        startupFailure = safeFailure(
          error instanceof SourcePathError || error instanceof DeploymentPathError
            ? error.code
            : error instanceof BackendManagerError ? error.code : 'source_mode_unavailable',
        )
        publishStatus(startupFailure)
      }
    }
  }).catch(() => {
    startupFailure = safeFailure('desktop_startup_failed')
    publishStatus(startupFailure)
  })

  app.on('activate', () => createManagerWindow())
}

module.exports = {
  MANAGER_ORIGIN,
  MANAGER_URL,
  safeFailure,
  configureNavigation,
  currentStatus,
  openWorkspace,
  requestQuit,
}
