const { EventEmitter } = require('node:events')
const http = require('node:http')
const { spawn } = require('node:child_process')
const { randomBytes } = require('node:crypto')
const path = require('node:path')

const {
  JsonLineDecoder,
  ProtocolError,
  validateInspectRecord,
  validateInspectErrorRecord,
  validateChildRecord,
} = require('./protocol')

const SAFE_ENV_KEYS = [
  'APPDATA', 'HOMEDRIVE', 'HOMEPATH', 'LOCALAPPDATA', 'PATH', 'SYSTEMROOT',
  'TEMP', 'TMP', 'USERPROFILE', 'WINDIR',
]

class BackendManagerError extends Error {
  constructor(code, stage = 'host') {
    super(code)
    this.name = 'BackendManagerError'
    this.code = code
    this.stage = stage
  }
}

function createChildEnvironment({
  configPath,
  nonce,
  environmentMode = 'source',
  pythonPath,
  sitePackagesPath,
  venvScriptsPath,
  source = process.env,
}) {
  if (!['source', 'packaged'].includes(environmentMode)) throw new TypeError('Unsupported backend environment mode')
  const env = {}
  for (const key of SAFE_ENV_KEYS) {
    if (typeof source[key] === 'string') env[key] = source[key]
  }
  env.PYTHONUTF8 = '1'
  env.PYTHONIOENCODING = 'utf-8'
  if (environmentMode === 'source') {
    const searchPath = [venvScriptsPath, pythonPath ? path.dirname(pythonPath) : null, env.PATH]
      .filter(Boolean)
      .join(path.delimiter)
    if (searchPath) env.PATH = searchPath
    env.PYTHONDONTWRITEBYTECODE = '1'
    env.PYTHONNOUSERSITE = '1'
    env.PYTHONPATH = sitePackagesPath
  }
  env.TRIP_PLANNER_ENV_FILE = configPath
  if (nonce) env.TRIP_DESKTOP_NONCE = nonce
  return env
}

function safeCode(code, fallback = 'backend_error') {
  return typeof code === 'string' && /^[a-z0-9_]{1,64}$/.test(code) ? code : fallback
}

function makeStatus(phase, details = {}) {
  return Object.freeze({
    phase,
    stage: details.stage || null,
    errorCode: details.errorCode || null,
    host: details.host || null,
    port: details.port || null,
    origin: details.origin || null,
    appEnv: details.appEnv || null,
    appVersion: details.appVersion || null,
    dataDir: details.dataDir || null,
    frontendDist: details.frontendDist || null,
    configExists: details.configExists ?? null,
    llmConfigured: details.llmConfigured ?? null,
    amapConfigured: details.amapConfigured ?? null,
    mobileEnabled: details.mobileEnabled ?? null,
    workerEnabled: details.workerEnabled ?? null,
  })
}

function inspectStatus(record) {
  return {
    host: record.host,
    port: record.port,
    origin: record.origin,
    appEnv: record.app_env || null,
    appVersion: record.app_version || null,
    dataDir: record.data_dir,
    frontendDist: record.frontend_dist,
    configExists: record.config_exists,
    llmConfigured: record.llm_configured,
    amapConfigured: record.amap_configured,
    mobileEnabled: record.mobile_enabled ?? null,
    workerEnabled: record.worker_enabled ?? null,
  }
}

function probeHealth(origin, timeoutMs = 2500) {
  return new Promise((resolve, reject) => {
    let url
    try {
      url = new URL(`${origin}/health`)
    } catch {
      reject(new BackendManagerError('invalid_health_origin', 'health'))
      return
    }
    if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || url.username || url.password) {
      reject(new BackendManagerError('invalid_health_origin', 'health'))
      return
    }

    const request = http.get(url, { headers: { accept: 'application/json' } }, (response) => {
      const chunks = []
      let bytes = 0
      response.on('data', (chunk) => {
        bytes += chunk.length
        if (bytes > 16 * 1024) {
          request.destroy(new BackendManagerError('health_response_too_large', 'health'))
          return
        }
        chunks.push(chunk)
      })
      response.on('end', () => {
        if (response.statusCode !== 200) {
          reject(new BackendManagerError('health_status_not_200', 'health'))
          return
        }
        let body
        try {
          body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
        } catch {
          reject(new BackendManagerError('health_invalid_json', 'health'))
          return
        }
        if (!body || body.status !== 'healthy') {
          reject(new BackendManagerError('health_not_healthy', 'health'))
          return
        }
        resolve(body)
      })
    })
    request.setTimeout(timeoutMs, () => request.destroy(new BackendManagerError('health_timeout', 'health')))
    request.once('error', (error) => {
      reject(error instanceof BackendManagerError
        ? error
        : new BackendManagerError('health_unreachable', 'health'))
    })
  })
}

function drainStderr(stream) {
  if (stream && typeof stream.on === 'function') stream.on('data', () => {})
}

function collectInspect(child, timeoutMs) {
  return new Promise((resolve, reject) => {
    const records = []
    let protocolError = null
    let settled = false
    let decoder
    let timer

    const finishError = (error) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      reject(error)
    }
    try {
      decoder = new JsonLineDecoder({
        onRecord: (record) => {
          records.push(record)
          if (records.length > 1) protocolError = new ProtocolError('multiple_inspect_records')
        },
        onError: (error) => { protocolError = error },
      })
    } catch {
      finishError(new BackendManagerError('inspect_protocol_error', 'inspect'))
      return
    }

    child.stdout.on('data', (chunk) => decoder.push(chunk))
    child.stdout.once('end', () => decoder.end())
    drainStderr(child.stderr)
    child.once('error', () => finishError(new BackendManagerError('inspect_spawn_failed', 'inspect')))
    const onClose = (code) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (protocolError) {
        reject(new BackendManagerError(protocolError.code, 'inspect'))
        return
      }
      if (records.length === 1 && records[0]?.type === 'inspect_error') {
        let failure
        try {
          failure = validateInspectErrorRecord(records[0])
        } catch {
          reject(new BackendManagerError('invalid_inspect_error', 'inspect'))
          return
        }
        if (code !== 2) {
          reject(new BackendManagerError('invalid_inspect_error', 'inspect'))
          return
        }
        reject(new BackendManagerError(failure.code, failure.stage))
        return
      }
      if (code !== 0) {
        reject(new BackendManagerError('inspect_failed', 'inspect'))
        return
      }
      if (records.length !== 1) {
        reject(new BackendManagerError('inspect_missing_record', 'inspect'))
        return
      }
      try {
        resolve(validateInspectRecord(records[0]))
      } catch (error) {
        reject(new BackendManagerError(safeCode(error.code, 'invalid_inspect'), 'inspect'))
      }
    }
    child.once('close', onClose)
    timer = setTimeout(() => {
      const error = new BackendManagerError('inspect_timeout', 'inspect')
      try {
        if (typeof child.kill === 'function') child.kill()
      } catch {}
      finishError(error)
    }, timeoutMs)
    if (child.exitCode !== null || child.signalCode !== null) {
      queueMicrotask(() => onClose(child.exitCode, child.signalCode))
    }
  })
}

class BackendManager extends EventEmitter {
  constructor({
    pythonPath,
    entryPath,
    projectRoot,
    configPath,
    commandPath = pythonPath,
    commandPrefixArgs,
    workingDirectory = projectRoot,
    environmentMode = 'source',
    inspectArgs = [],
    serveArgs = [],
    validateInspection,
    sitePackagesPath = path.resolve(projectRoot || '.', '.venv', 'Lib', 'site-packages'),
    venvScriptsPath = path.resolve(projectRoot || '.', '.venv', 'Scripts'),
    spawnProcess = spawn,
    probeHealth: healthProbe = probeHealth,
    nonceFactory = () => randomBytes(16).toString('hex'),
    startupTimeoutMs = 60000,
    inspectTimeoutMs = 15000,
    stopTimeoutMs = 60000,
    environment = process.env,
  }) {
    super()
    if (!['source', 'packaged'].includes(environmentMode)) throw new TypeError('Unsupported backend environment mode')
    const prefixArgs = commandPrefixArgs === undefined
      ? (entryPath ? [entryPath] : [])
      : commandPrefixArgs
    if (!Array.isArray(prefixArgs) || prefixArgs.some((value) => typeof value !== 'string')) {
      throw new TypeError('commandPrefixArgs must be an array of strings')
    }
    for (const [name, value] of Object.entries({ commandPath, workingDirectory, configPath })) {
      if (typeof value !== 'string' || !path.isAbsolute(value)) {
        throw new TypeError(`${name} must be an absolute path`)
      }
    }
    if (!Array.isArray(inspectArgs) || inspectArgs.some((value) => typeof value !== 'string')) {
      throw new TypeError('inspectArgs must be an array of strings')
    }
    if (!Array.isArray(serveArgs) || serveArgs.some((value) => typeof value !== 'string')) {
      throw new TypeError('serveArgs must be an array of strings')
    }
    if (validateInspection !== undefined && typeof validateInspection !== 'function') {
      throw new TypeError('validateInspection must be a function')
    }
    if (environmentMode === 'source') {
      for (const [name, value] of Object.entries({ pythonPath, entryPath, projectRoot, sitePackagesPath, venvScriptsPath })) {
        if (typeof value !== 'string' || !path.isAbsolute(value)) {
          throw new TypeError(`${name} must be an absolute path`)
        }
      }
      if (commandPath !== pythonPath || workingDirectory !== projectRoot) {
        throw new TypeError('source launch command must preserve the source interpreter and project root')
      }
      if (prefixArgs.length !== 1 || path.resolve(prefixArgs[0]) !== path.resolve(entryPath)) {
        throw new TypeError('source launch arguments must begin with the backend entry path')
      }
    } else if (prefixArgs.length !== 0) {
      throw new TypeError('packaged launch must not prepend a Python script')
    }
    this.pythonPath = pythonPath
    this.entryPath = entryPath
    this.projectRoot = projectRoot
    this.configPath = configPath
    this.commandPath = commandPath
    this.commandPrefixArgs = Object.freeze([...prefixArgs])
    this.workingDirectory = workingDirectory
    this.environmentMode = environmentMode
    this.inspectArgs = Object.freeze([...inspectArgs])
    this.serveArgs = Object.freeze([...serveArgs])
    this.validateInspection = validateInspection || null
    this.sitePackagesPath = environmentMode === 'source' ? sitePackagesPath : null
    this.venvScriptsPath = environmentMode === 'source' ? venvScriptsPath : null
    this.spawnProcess = spawnProcess
    this.healthProbe = healthProbe
    this.nonceFactory = nonceFactory
    this.startupTimeoutMs = startupTimeoutMs
    this.inspectTimeoutMs = inspectTimeoutMs
    this.stopTimeoutMs = stopTimeoutMs
    this.environment = environment
    this._status = makeStatus('idle')
    this._startPromise = null
    this._stopPromise = null
    this._inspectStopPromise = null
    this._stopResolve = null
    this._stopReject = null
    this._stopTimer = null
    this._stopRequested = false
    this._inspectChild = null
    this._child = null
    this._identity = null
    this._protocolState = { started: false, stopAccepted: false, stopped: false }
    this._stopSent = false
    this._startSettled = false
    this._startResolve = null
    this._startReject = null
    this._childClosed = false
    this._lastFailure = null
  }

  get status() {
    return { ...this._status }
  }

  get isProcessActive() {
    return Boolean(
      this._child
      && !this._childClosed
      && this._child.exitCode === null
      && this._child.signalCode === null,
    )
  }

  start() {
    if (this._status.phase === 'ready') return Promise.resolve(this.status)
    if (this._startPromise) return this._startPromise
    if (this._child && !this._childClosed) {
      return Promise.reject(new BackendManagerError('backend_owned_process_alive', 'process'))
    }
    if (this._status.phase === 'stopping') {
      return Promise.reject(new BackendManagerError('backend_stopping'))
    }

    this._stopRequested = false
    this._stopSent = false
    this._lastFailure = null
    this._protocolState = { started: false, stopAccepted: false, stopped: false }
    this.#setStatus(makeStatus('inspecting'))
    this._startPromise = this.#startInternal()
    this._startPromise.finally(() => {
      this._startPromise = null
    }).catch(() => {})
    return this._startPromise
  }

  async #startInternal() {
    try {
      const inspection = await this.#inspect()
      this.#setStatus(makeStatus('starting', inspectStatus(inspection)))
      if (this._stopRequested) {
        this.#setStatus(makeStatus('stopped', inspectStatus(inspection)))
        return this.status
      }
      if (this.validateInspection) {
        try {
          await this.validateInspection(inspection)
        } catch (error) {
          if (error instanceof BackendManagerError) throw error
          throw new BackendManagerError(safeCode(error && error.code, 'packaged_path_invalid'), 'paths')
        }
      }
      if (this._stopRequested) {
        this.#setStatus(makeStatus('stopped', inspectStatus(inspection)))
        return this.status
      }
      return await this.#serve(inspection)
    } catch (error) {
      const normalized = this.#normalizeError(error)
      if (!this._stopRequested || this._status.phase !== 'stopping') {
        this._lastFailure = normalized
        this.#setStatus(makeStatus('error', {
          stage: normalized.stage,
          errorCode: normalized.code,
          ...this.#currentEndpoint(),
        }))
      }
      if (this._child && !this._childClosed) {
        try {
          await this.#requestStop()
        } catch {}
      }
      throw this.#normalizeError(error)
    }
  }

  async #inspect() {
    const args = [
      ...this.commandPrefixArgs,
      'inspect', '--config', this.configPath,
      ...this.inspectArgs,
    ]
    let child
    try {
      child = this.spawnProcess(this.commandPath, args, {
        cwd: this.workingDirectory,
        env: createChildEnvironment({
          configPath: this.configPath,
          environmentMode: this.environmentMode,
          pythonPath: this.pythonPath,
          sitePackagesPath: this.sitePackagesPath,
          venvScriptsPath: this.venvScriptsPath,
          source: this.environment,
        }),
        shell: false,
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
      })
    } catch {
      throw new BackendManagerError('inspect_spawn_failed', 'inspect')
    }
    this._inspectChild = child
    try {
      return await collectInspect(child, this.inspectTimeoutMs).then((record) => {
        return validateInspectRecord(record, { expectedConfigPath: this.configPath })
      })
    } finally {
      if (this._inspectChild === child) this._inspectChild = null
    }
  }

  #serve(inspection) {
    const nonce = this.nonceFactory()
    if (typeof nonce !== 'string' || !/^[0-9a-f]{32,128}$/i.test(nonce)) {
      return Promise.reject(new BackendManagerError('invalid_nonce', 'host'))
    }
    const args = [
      ...this.commandPrefixArgs,
      'serve',
      '--config', this.configPath,
      '--host', inspection.host,
      '--port', String(inspection.port),
      '--data-dir', inspection.data_dir,
      '--frontend-dist', inspection.frontend_dist,
      ...this.serveArgs,
    ]
    let child
    try {
      child = this.spawnProcess(this.commandPath, args, {
        cwd: this.workingDirectory,
        env: createChildEnvironment({
          configPath: this.configPath,
          nonce,
          environmentMode: this.environmentMode,
          pythonPath: this.pythonPath,
          sitePackagesPath: this.sitePackagesPath,
          venvScriptsPath: this.venvScriptsPath,
          source: this.environment,
        }),
        shell: false,
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'pipe'],
      })
    } catch {
      return Promise.reject(new BackendManagerError('serve_spawn_failed', 'process'))
    }
    this._child = child
    this._childClosed = false
    this._identity = { nonce, pid: child.pid, expected: {
      host: inspection.host,
      port: inspection.port,
      origin: inspection.origin,
    } }
    this._protocolState = { started: false, stopAccepted: false, stopped: false }
    this._stopSent = false
    this._startSettled = false

    return new Promise((resolve, reject) => {
      let startupTimer = null
      let protocolFailed = false
      this._startResolve = resolve
      this._startReject = reject

      const settleStart = (error, value) => {
        if (this._startSettled) return
        this._startSettled = true
        clearTimeout(startupTimer)
        if (error) reject(error)
        else resolve(value)
      }
      const failStart = (error, { stopChild = false, protocol = false } = {}) => {
        const normalized = this.#normalizeError(error)
        if (protocol) protocolFailed = true
        this._lastFailure = normalized
        this.#setStatus(makeStatus('error', {
          stage: normalized.stage,
          errorCode: normalized.code,
          ...inspectStatus(inspection),
        }))
        settleStart(normalized)
        if (stopChild && !this._stopRequested && !this._childClosed) {
          void this.#requestStop().catch(() => {})
        }
      }
      const onRecord = async (record) => {
        if (protocolFailed) return
        let accepted
        try {
          accepted = validateChildRecord(record, this._identity, this._protocolState)
        } catch (error) {
          failStart(new BackendManagerError(safeCode(error.code, 'protocol_error'), 'protocol'), {
            stopChild: true,
            protocol: true,
          })
          return
        }

        if (accepted.type === 'starting') {
          this._protocolState.started = true
          this.#setStatus(makeStatus('starting', inspectStatus(inspection)))
          return
        }
        if (accepted.type === 'ready') {
          if (this._stopRequested) {
            settleStart(new BackendManagerError('startup_cancelled', 'startup'))
            return
          }
          try {
            const health = await this.healthProbe(inspection.origin)
            if (!health || health.status !== 'healthy') {
              throw new BackendManagerError('health_not_healthy', 'health')
            }
            if (this._childClosed) throw new BackendManagerError('backend_exited', 'health')
            if (this._stopRequested) {
              settleStart(new BackendManagerError('startup_cancelled', 'startup'))
              return
            }
            if (protocolFailed) return
            this.#setStatus(makeStatus('ready', inspectStatus(inspection)))
            settleStart(null, this.status)
          } catch (error) {
            if (this._stopRequested && error.code === 'startup_cancelled') {
              settleStart(error)
            } else {
              failStart(error, { stopChild: true })
            }
          }
          return
        }
        if (accepted.type === 'error') {
          failStart(new BackendManagerError(accepted.code, accepted.stage))
          return
        }
        if (accepted.type === 'stop_accepted') {
          this._protocolState.stopAccepted = true
          if (!this._stopRequested && this._status.phase !== 'error') {
            failStart(new BackendManagerError('unexpected_stop', 'shutdown'), { stopChild: true })
          }
          return
        }
        if (accepted.type === 'stopped') {
          this._protocolState.stopped = true
        }
      }

      const onProtocolError = (error) => {
        failStart(new BackendManagerError(error.code, 'protocol'), {
          stopChild: true,
          protocol: true,
        })
      }
      const decoder = new JsonLineDecoder({ onRecord: (record) => { void onRecord(record) }, onError: onProtocolError })
      child.stdout.on('data', (chunk) => decoder.push(chunk))
      child.stdout.once('end', () => decoder.end())
      drainStderr(child.stderr)
      child.once('error', () => failStart(new BackendManagerError('serve_process_error', 'process'), { stopChild: true }))

      const onClose = (code, signal) => {
        this._childClosed = true
        clearTimeout(startupTimer)
        if (!this._startSettled) {
          failStart(new BackendManagerError(
            code === 0 ? 'backend_exited_before_ready' : 'backend_start_failed',
            'startup',
          ))
        }
        if (this._stopRequested) {
          if (code === 0 && this._protocolState.stopped) {
            if (this._lastFailure) {
              this.#setStatus(makeStatus('error', {
                stage: this._lastFailure.stage,
                errorCode: this._lastFailure.code,
                ...inspectStatus(inspection),
              }))
            } else {
              this.#setStatus(makeStatus('stopped', inspectStatus(inspection)))
            }
            this.#resolveStop(this.status)
          } else {
            const error = new BackendManagerError(
              code === 0 ? 'stop_unconfirmed' : 'backend_stop_failed',
              'shutdown',
            )
            const preserveBindConflict = code !== 0
              && this._lastFailure?.stage === 'bind'
              && this._lastFailure?.code === 'address_in_use'
            const visibleError = preserveBindConflict ? this._lastFailure : error
            this.#setStatus(makeStatus('error', {
              stage: visibleError.stage,
              errorCode: visibleError.code,
              ...inspectStatus(inspection),
            }))
            this.#rejectStop(error)
          }
        } else {
          const error = new BackendManagerError(
            code === 0 ? 'backend_exited' : 'backend_failed',
            signal ? 'signal' : 'process',
          )
          if (this._status.phase !== 'error') {
            this._lastFailure = error
            this.#setStatus(makeStatus('error', {
              stage: error.stage,
              errorCode: error.code,
              ...inspectStatus(inspection),
            }))
          }
        }
      }
      child.once('close', onClose)

      startupTimer = setTimeout(() => {
        failStart(new BackendManagerError('startup_timeout', 'startup'), { stopChild: true })
      }, this.startupTimeoutMs)
      if (this._childClosed || child.exitCode !== null || child.signalCode !== null) {
        queueMicrotask(() => onClose(child.exitCode, child.signalCode))
      }

      if (this._stopRequested && !this._childClosed) {
        settleStart(new BackendManagerError('startup_cancelled', 'startup'))
        void this.#requestStop().catch(() => {})
      }
    })
  }

  stop() {
    if (this._status.phase === 'idle' || this._status.phase === 'stopped') {
      return Promise.resolve(this.status)
    }
    if (this._stopPromise) return this._stopPromise
    this._stopRequested = true
    if (this._inspectChild && !this._child) {
      if (this._inspectStopPromise) return this._inspectStopPromise
      this.#setStatus(makeStatus('stopping', this.#currentEndpoint()))
      const pendingStart = this._startPromise
      const inspectStopPromise = Promise.resolve(pendingStart).catch(() => {}).then(() => {
        if (this._child && !this._childClosed) return this.#beginChildStop()
        if (this._status.phase === 'stopping' && !this._lastFailure) {
          this.#setStatus(makeStatus('stopped', this.#currentEndpoint()))
        }
        return this.status
      })
      this._inspectStopPromise = inspectStopPromise.finally(() => {
        if (this._inspectStopPromise === wrappedPromise) this._inspectStopPromise = null
      })
      const wrappedPromise = this._inspectStopPromise
      return wrappedPromise
    }
    if (!this._child || this._childClosed) return Promise.resolve(this.status)
    if (this._child.exitCode !== null || this._child.signalCode !== null) {
      return Promise.resolve(this._startPromise).catch(() => {}).then(() => this.status)
    }
    return this.#beginChildStop()
  }

  #beginChildStop() {
    if (this._stopPromise) return this._stopPromise
    if (!this._child || this._childClosed) return Promise.resolve(this.status)
    const stoppingChild = this._child
    this.#setStatus(makeStatus('stopping', {
      ...this.#currentEndpoint(),
      ...(this._lastFailure ? { stage: this._lastFailure.stage, errorCode: this._lastFailure.code } : {}),
    }))
    let resolveStop
    let rejectStop
    const stopPromise = new Promise((resolve, reject) => {
      resolveStop = resolve
      rejectStop = reject
    })
    this._stopPromise = stopPromise
    this._stopResolve = resolveStop
    this._stopReject = rejectStop
    const timer = setTimeout(() => {
      if (this._childClosed || this._child !== stoppingChild) return
      this.#setStatus(makeStatus('stopping', {
        ...this.#currentEndpoint(),
        stage: 'shutdown',
        errorCode: 'stop_still_waiting',
      }))
      this.#rejectStop(new BackendManagerError('stop_still_waiting', 'shutdown'))
    }, this.stopTimeoutMs)
    stopPromise.finally(() => clearTimeout(timer)).catch(() => {})
    void this.#sendStopMessage()
    return stopPromise
  }

  async #requestStop() {
    if (this._stopPromise) return this._stopPromise
    return this.stop()
  }

  async #sendStopMessage() {
    if (this._stopSent || !this._child || this._childClosed) return
    this._stopSent = true
    const message = JSON.stringify({
      protocol: 1,
      type: 'stop',
      nonce: this._identity.nonce,
    }) + '\n'
    await new Promise((resolve, reject) => {
      try {
        this._child.stdin.write(message, 'utf8', (error) => {
          if (error) reject(new BackendManagerError('stop_write_failed', 'shutdown'))
          else resolve()
        })
      } catch {
        reject(new BackendManagerError('stop_write_failed', 'shutdown'))
      }
    }).catch((error) => {
      this.#setStatus(makeStatus('stopping', {
        ...this.#currentEndpoint(),
        stage: 'shutdown',
        errorCode: this.#normalizeError(error).code,
      }))
    })
  }

  #resolveStop(value) {
    if (this._stopResolve) {
      this._stopResolve(value)
      this._stopResolve = null
      this._stopReject = null
      this._stopPromise = null
    }
  }

  #rejectStop(error) {
    if (this._stopReject) {
      this._stopReject(error)
      this._stopResolve = null
      this._stopReject = null
      this._stopPromise = null
    }
  }

  #normalizeError(error) {
    if (error instanceof BackendManagerError) return error
    return new BackendManagerError(safeCode(error && error.code), 'host')
  }

  #currentEndpoint() {
    return {
      ...(this._status.host ? { host: this._status.host } : {}),
      ...(this._status.port ? { port: this._status.port } : {}),
      ...(this._status.origin ? { origin: this._status.origin } : {}),
      ...(this._status.appEnv ? { appEnv: this._status.appEnv } : {}),
      ...(this._status.appVersion ? { appVersion: this._status.appVersion } : {}),
      ...(this._status.dataDir ? { dataDir: this._status.dataDir } : {}),
      ...(this._status.frontendDist ? { frontendDist: this._status.frontendDist } : {}),
      ...(this._status.configExists !== null ? { configExists: this._status.configExists } : {}),
      ...(this._status.llmConfigured !== null ? { llmConfigured: this._status.llmConfigured } : {}),
      ...(this._status.amapConfigured !== null ? { amapConfigured: this._status.amapConfigured } : {}),
      ...(this._status.mobileEnabled !== null ? { mobileEnabled: this._status.mobileEnabled } : {}),
      ...(this._status.workerEnabled !== null ? { workerEnabled: this._status.workerEnabled } : {}),
    }
  }

  #setStatus(status) {
    this._status = status
    this.emit('status', this.status)
  }
}

module.exports = {
  BackendManager,
  BackendManagerError,
  createChildEnvironment,
  probeHealth,
}
