const test = require('node:test')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const { PassThrough, Writable } = require('node:stream')

const { BackendManager } = require('../src/backend-manager')

const inspectResult = {
  protocol: 1,
  type: 'inspect',
  config_exists: true,
  config_valid: true,
  config_path: 'D:\\temp\\trip\\desktop.env',
  app_env: 'production',
  app_version: '1.0.0',
  host: '127.0.0.1',
  port: 8791,
  origin: 'http://127.0.0.1:8791',
  data_dir: 'D:\\temp\\trip\\data',
  frontend_dist: 'D:\\temp\\trip\\dist',
  llm_configured: false,
  amap_configured: false,
  mobile_enabled: false,
  worker_enabled: false,
}

class FakeChild extends EventEmitter {
  constructor(pid) {
    super()
    this.pid = pid
    this.stdout = new PassThrough()
    this.stderr = new PassThrough()
    this.stdinChunks = []
    this.stdin = new Writable({
      write: (chunk, _encoding, callback) => {
        this.stdinChunks.push(chunk.toString('utf8'))
        callback()
      },
    })
    this.exitCode = null
    this.signalCode = null
  }

  send(record) {
    this.stdout.write(`${JSON.stringify(record)}\n`)
  }

  close(code = 0) {
    this.exitCode = code
    this.stdout.end()
    this.stderr.end()
    this.emit('close', code, null)
  }
}

function waitFor(predicate) {
  return new Promise((resolve, reject) => {
    const deadline = Date.now() + 1000
    const poll = () => {
      if (predicate()) return resolve()
      if (Date.now() > deadline) return reject(new Error('condition timeout'))
      setImmediate(poll)
    }
    poll()
  })
}

function makeManager({
  onSpawn,
  probeHealth = async () => ({ status: 'healthy' }),
  timeoutMs = 500,
  environment = process.env,
} = {}) {
  let nextPid = 4100
  const spawnCalls = []
  const manager = new BackendManager({
    pythonPath: 'D:\\Python313\\python.exe',
    entryPath: 'D:\\repo\\backend\\desktop_entry.py',
    projectRoot: 'D:\\repo',
    sitePackagesPath: 'D:\\repo\\.venv\\Lib\\site-packages',
    venvScriptsPath: 'D:\\repo\\.venv\\Scripts',
    configPath: 'D:\\temp\\trip\\desktop.env',
    spawnProcess: (command, args, options) => {
      const child = new FakeChild(++nextPid)
      spawnCalls.push({ command, args, options, child })
      onSpawn?.({ command, args, options, child, spawnCalls })
      return child
    },
    environment,
    probeHealth,
    nonceFactory: () => 'ab'.repeat(16),
    startupTimeoutMs: timeoutMs,
    stopTimeoutMs: timeoutMs,
  })
  return { manager, spawnCalls }
}

test('starts owned child only after validated inspect and requires nonce/PID/origin plus real health', async () => {
  let healthChecks = 0
  const { manager, spawnCalls } = makeManager({
    onSpawn: ({ args, child }) => {
      if (args[1] === 'inspect') {
        setImmediate(() => {
          child.send(inspectResult)
          child.close(0)
        })
        return
      }
      setImmediate(() => child.send({
        protocol: 1,
        type: 'starting',
        nonce: 'ab'.repeat(16),
        pid: child.pid,
      }))
    },
    probeHealth: async (origin) => {
      healthChecks += 1
      assert.equal(origin, 'http://127.0.0.1:8791')
      return { status: 'healthy' }
    },
    environment: {
      PATH: 'C:\\Windows\\System32',
      OPENAI_API_KEY: 'do-not-forward',
      PYTHONPATH: 'do-not-forward-pythonpath',
    },
  })

  const startPromise = manager.start()
  await waitFor(() => spawnCalls.length === 2)
  const serve = spawnCalls[1].child
  await waitFor(() => manager._protocolState.started)
  assert.deepEqual(spawnCalls[0].args.slice(1), ['inspect', '--config', 'D:\\temp\\trip\\desktop.env'])
  assert.deepEqual(spawnCalls[1].args.slice(1), [
    'serve', '--config', 'D:\\temp\\trip\\desktop.env',
    '--host', '127.0.0.1', '--port', '8791',
    '--data-dir', 'D:\\temp\\trip\\data',
    '--frontend-dist', 'D:\\temp\\trip\\dist',
  ])
  assert.equal(spawnCalls[1].options.shell, false)
  assert.equal(spawnCalls[1].options.windowsHide, true)
  assert.equal(spawnCalls[1].options.env.OPENAI_API_KEY, undefined)
  assert.equal(spawnCalls[1].options.env.PYTHONPATH, 'D:\\repo\\.venv\\Lib\\site-packages')
  assert.equal(spawnCalls[1].options.env.PATH.startsWith('D:\\repo\\.venv\\Scripts'), true)
  assert.equal(spawnCalls[1].options.env.TRIP_DESKTOP_NONCE, 'ab'.repeat(16))

  serve.send({ protocol: 1, type: 'ready', nonce: 'ab'.repeat(16), pid: serve.pid, ...{
    host: '127.0.0.1', port: 8791, origin: 'http://127.0.0.1:8791',
  } })
  await startPromise
  assert.equal(healthChecks, 1)
  assert.equal(manager.status.phase, 'ready')

  const stopPromise = manager.stop()
  assert.equal(manager.status.phase, 'stopping')
  assert.deepEqual(JSON.parse(serve.stdinChunks[0]), {
    protocol: 1, type: 'stop', nonce: 'ab'.repeat(16),
  })
  serve.send({ protocol: 1, type: 'stop_accepted', nonce: 'ab'.repeat(16), pid: serve.pid })
  await new Promise((resolve) => setImmediate(resolve))
  assert.equal(manager.status.phase, 'stopping')
  serve.send({ protocol: 1, type: 'stopped', nonce: 'ab'.repeat(16), pid: serve.pid })
  serve.close(0)
  await stopPromise
  assert.equal(manager.status.phase, 'stopped')
})

test('packaged launch directly spawns the frozen executable without source Python paths', async () => {
  const commandPath = 'D:\\portable\\TripPlanner\\resources\\backend-runtime\\trip-backend.exe'
  const installRoot = 'D:\\portable\\TripPlanner'
  const configPath = 'D:\\temp\\trip\\desktop.env'
  const inspectArgs = [
    '--frontend-dist', 'D:\\portable\\TripPlanner\\resources\\frontend-dist',
    '--packaged-root', installRoot,
  ]
  const serveArgs = ['--packaged-root', installRoot]
  const spawnCalls = []
  let nextPid = 8100
  const manager = new BackendManager({
    commandPath,
    commandPrefixArgs: [],
    workingDirectory: installRoot,
    environmentMode: 'packaged',
    configPath,
    inspectArgs,
    serveArgs,
    spawnProcess: (command, args, options) => {
      const child = new FakeChild(++nextPid)
      spawnCalls.push({ command, args, options, child })
      setImmediate(() => {
        if (args[0] === 'inspect') {
          child.send({ ...inspectResult, config_path: configPath })
          child.close(0)
        } else {
          child.send({ protocol: 1, type: 'starting', nonce: 'ab'.repeat(16), pid: child.pid })
        }
      })
      return child
    },
    environment: {
      PATH: 'C:\\Windows\\System32',
      PYTHONPATH: 'must-not-be-forwarded',
      PYTHONHOME: 'must-not-be-forwarded-either',
      VIRTUAL_ENV: 'must-not-be-forwarded',
      OPENAI_API_KEY: 'must-not-be-forwarded',
    },
    probeHealth: async () => ({ status: 'healthy' }),
    nonceFactory: () => 'ab'.repeat(16),
    startupTimeoutMs: 500,
    stopTimeoutMs: 500,
  })

  const startPromise = manager.start()
  await waitFor(() => spawnCalls.length === 2 && manager._protocolState.started)
  const inspect = spawnCalls[0]
  const serve = spawnCalls[1]
  assert.equal(inspect.command, commandPath)
  assert.deepEqual(inspect.args, ['inspect', '--config', configPath, ...inspectArgs])
  assert.equal(inspect.options.cwd, installRoot)
  assert.equal(inspect.options.shell, false)
  assert.equal(inspect.options.windowsHide, true)
  assert.equal(inspect.options.env.PYTHONPATH, undefined)
  assert.equal(inspect.options.env.PYTHONHOME, undefined)
  assert.equal(inspect.options.env.VIRTUAL_ENV, undefined)
  assert.equal(inspect.options.env.OPENAI_API_KEY, undefined)
  assert.equal(inspect.options.env.PYTHONUTF8, '1')
  assert.equal(inspect.options.env.PYTHONIOENCODING, 'utf-8')
  assert.equal(inspect.options.env.TRIP_PLANNER_ENV_FILE, configPath)
  assert.equal(serve.command, commandPath)
  assert.deepEqual(serve.args.slice(0, 13), [
    'serve', '--config', configPath,
    '--host', '127.0.0.1', '--port', '8791',
    '--data-dir', 'D:\\temp\\trip\\data',
    '--frontend-dist', 'D:\\temp\\trip\\dist',
    '--packaged-root', installRoot,
  ])

  serve.child.send({
    protocol: 1, type: 'ready', nonce: 'ab'.repeat(16), pid: serve.child.pid,
    host: '127.0.0.1', port: 8791, origin: 'http://127.0.0.1:8791',
  })
  await startPromise
  assert.equal(manager.status.phase, 'ready')
  const stopPromise = manager.stop()
  serve.child.send({ protocol: 1, type: 'stop_accepted', nonce: 'ab'.repeat(16), pid: serve.child.pid })
  serve.child.send({ protocol: 1, type: 'stopped', nonce: 'ab'.repeat(16), pid: serve.child.pid })
  serve.child.close(0)
  await stopPromise
  assert.equal(manager.status.phase, 'stopped')
})

test('packaged inspection guard blocks service spawn when the existing database is missing', async () => {
  const configPath = 'D:\\temp\\trip\\desktop.env'
  const spawnCalls = []
  let nextPid = 8200
  const manager = new BackendManager({
    commandPath: 'D:\\portable\\TripPlanner\\resources\\backend-runtime\\trip-backend.exe',
    commandPrefixArgs: [],
    workingDirectory: 'D:\\portable\\TripPlanner',
    environmentMode: 'packaged',
    configPath,
    spawnProcess: (command, args, options) => {
      const child = new FakeChild(++nextPid)
      spawnCalls.push({ command, args, options, child })
      setImmediate(() => {
        child.send({ ...inspectResult, config_path: configPath })
        child.close(0)
      })
      return child
    },
    validateInspection: () => {
      const error = new Error('database missing')
      error.code = 'database_missing'
      throw error
    },
    environment: { PATH: 'C:\\Windows\\System32', PYTHONPATH: 'not-forwarded' },
    startupTimeoutMs: 500,
    stopTimeoutMs: 500,
  })

  await assert.rejects(manager.start(), { code: 'database_missing' })
  assert.equal(spawnCalls.length, 1)
  assert.equal(spawnCalls[0].args[0], 'inspect')
  assert.equal(manager.status.phase, 'error')
  assert.equal(manager.status.errorCode, 'database_missing')
})

test('stop during asynchronous packaged path validation prevents the service spawn', async () => {
  const configPath = 'D:\\temp\\trip\\desktop.env'
  const spawnCalls = []
  let nextPid = 8250
  let finishValidation
  let validationStarted
  const validationEntered = new Promise((resolve) => { validationStarted = resolve })
  const manager = new BackendManager({
    commandPath: 'D:\\portable\\TripPlanner\\resources\\backend-runtime\\trip-backend.exe',
    commandPrefixArgs: [],
    workingDirectory: 'D:\\portable\\TripPlanner',
    environmentMode: 'packaged',
    configPath,
    spawnProcess: (command, args, options) => {
      const child = new FakeChild(++nextPid)
      spawnCalls.push({ command, args, options, child })
      setImmediate(() => {
        child.send({ ...inspectResult, config_path: configPath })
        child.close(0)
      })
      return child
    },
    validateInspection: () => {
      validationStarted()
      return new Promise((resolve) => { finishValidation = resolve })
    },
    environment: { PATH: 'C:\\Windows\\System32' },
    startupTimeoutMs: 500,
  })

  const startPromise = manager.start()
  await validationEntered
  assert.equal((await manager.stop()).phase, 'starting')
  finishValidation()
  const result = await startPromise
  assert.equal(result.phase, 'stopped')
  assert.equal(spawnCalls.length, 1)
  assert.equal(spawnCalls[0].args[0], 'inspect')
})

test('packaged inspect_error maps only the exact allowlisted failure DTO with exit code 2', async () => {
  const configPath = 'D:\\temp\\trip\\desktop.env'
  const spawnCalls = []
  let nextPid = 8300
  const manager = new BackendManager({
    commandPath: 'D:\\portable\\TripPlanner\\resources\\backend-runtime\\trip-backend.exe',
    commandPrefixArgs: [],
    workingDirectory: 'D:\\portable\\TripPlanner',
    environmentMode: 'packaged',
    configPath,
    spawnProcess: (command, args, options) => {
      const child = new FakeChild(++nextPid)
      spawnCalls.push({ command, args, options, child })
      setImmediate(() => {
        child.send({ protocol: 1, type: 'inspect_error', stage: 'config', code: 'database_missing' })
        child.close(2)
      })
      return child
    },
    startupTimeoutMs: 500,
  })

  await assert.rejects(manager.start(), { code: 'database_missing' })
  assert.equal(spawnCalls.length, 1)
  assert.equal(manager.status.phase, 'error')
  assert.equal(manager.status.stage, 'config')
  assert.equal(manager.status.errorCode, 'database_missing')
  assert.doesNotMatch(JSON.stringify(manager.status), /D:\\\\temp|private|trip_planner\.sqlite/i)
})

test('packaged inspect_error with extra path or wrong exit code remains a generic strict failure', async () => {
  for (const exitCode of [1, 2]) {
    const configPath = 'D:\\temp\\trip\\desktop.env'
    const spawnCalls = []
    let nextPid = 8400
    const manager = new BackendManager({
      commandPath: 'D:\\portable\\TripPlanner\\resources\\backend-runtime\\trip-backend.exe',
      commandPrefixArgs: [],
      workingDirectory: 'D:\\portable\\TripPlanner',
      environmentMode: 'packaged',
      configPath,
      spawnProcess: (command, args, options) => {
        const child = new FakeChild(++nextPid)
        spawnCalls.push({ command, args, options, child })
        setImmediate(() => {
          child.send({ protocol: 1, type: 'inspect_error', stage: 'config', code: 'database_missing', path: configPath })
          child.close(exitCode)
        })
        return child
      },
      startupTimeoutMs: 500,
    })

    await assert.rejects(manager.start(), { code: 'invalid_inspect_error' })
    assert.equal(spawnCalls.length, 1)
    assert.equal(manager.status.errorCode, 'invalid_inspect_error')
  }
})

test('foreign port health is never reused and child bind conflict becomes a safe error', async () => {
  let healthChecks = 0
  const { manager, spawnCalls } = makeManager({
    onSpawn: ({ args, child }) => {
      setImmediate(() => {
        if (args[1] === 'inspect') {
          child.send(inspectResult)
          child.close(0)
        } else {
          child.send({
            protocol: 1, type: 'error', nonce: 'ab'.repeat(16), pid: child.pid,
            stage: 'bind', code: 'address_in_use',
          })
          child.close(1)
        }
      })
    },
    probeHealth: async () => { healthChecks += 1; return { status: 'healthy' } },
  })

  await assert.rejects(manager.start(), { code: 'address_in_use' })
  assert.equal(spawnCalls.length, 2)
  assert.equal(healthChecks, 0)
  assert.equal(manager.status.phase, 'error')
  assert.equal(manager.status.errorCode, 'address_in_use')
})

test('a nonzero exit after a trusted bind-conflict event preserves the original port error', async () => {
  const { manager, spawnCalls } = makeManager({
    onSpawn: ({ args, child }) => {
      setImmediate(() => {
        if (args[1] === 'inspect') {
          child.send(inspectResult)
          child.close(0)
        } else {
          child.send({ protocol: 1, type: 'starting', nonce: 'ab'.repeat(16), pid: child.pid })
        }
      })
    },
  })

  const startPromise = manager.start()
  await waitFor(() => spawnCalls.length === 2 && manager._protocolState.started)
  const child = spawnCalls[1].child
  const rejectedStart = assert.rejects(startPromise, { code: 'address_in_use' })
  child.send({
    protocol: 1,
    type: 'error',
    nonce: 'ab'.repeat(16),
    pid: child.pid,
    stage: 'bind',
    code: 'address_in_use',
  })
  await waitFor(() => child.stdinChunks.length === 1)
  const rejectedStop = assert.rejects(manager.stop(), { code: 'backend_stop_failed' })
  child.close(1)
  await rejectedStop
  await rejectedStart
  assert.equal(manager.status.phase, 'error')
  assert.equal(manager.status.stage, 'bind')
  assert.equal(manager.status.errorCode, 'address_in_use')
})

test('rejects wrong child identity without exposing output and never marks stop complete before exit', async () => {
  const { manager, spawnCalls } = makeManager({
    onSpawn: ({ args, child }) => {
      setImmediate(() => {
        if (args[1] === 'inspect') {
          child.send(inspectResult)
          child.close(0)
        } else {
          child.send({
            protocol: 1, type: 'starting', nonce: 'ab'.repeat(16), pid: child.pid,
          })
          child.send({
            protocol: 1, type: 'ready', nonce: 'cd'.repeat(16), pid: child.pid,
            host: '127.0.0.1', port: 8791, origin: 'http://127.0.0.1:8791',
          })
        }
      })
    },
  })

  const startPromise = manager.start()
  await waitFor(() => spawnCalls.length === 2)
  const child = spawnCalls[1].child
  const rejectedStart = assert.rejects(startPromise, { code: 'identity_mismatch' })
  await waitFor(() => child.stdinChunks.length === 1)
  assert.equal(manager.status.phase, 'stopping')
  assert.equal(manager.status.errorCode, 'identity_mismatch')
  assert.doesNotMatch(JSON.stringify(manager.status), /cdcd|D:\\\\repo/)

  const stopPromise = assert.rejects(manager.stop(), { code: 'backend_stop_failed' })
  child.close(1)
  await stopPromise
  await rejectedStart
  assert.equal(manager.status.phase, 'error')
  assert.equal(manager.status.errorCode, 'backend_stop_failed')
})

test('configuration missing prevents serving and stopping an inspect failure remains safe', async () => {
  let inspectCount = 0
  const { manager, spawnCalls } = makeManager({
    onSpawn: ({ args, child }) => {
      if (args[1] === 'inspect') {
        inspectCount += 1
        setImmediate(() => {
          child.send({ ...inspectResult, config_exists: false })
          child.close(0)
        })
      }
    },
  })
  await assert.rejects(manager.start(), { code: 'config_missing' })
  assert.equal(inspectCount, 1)
  assert.equal(spawnCalls.length, 1)
  assert.equal(manager.status.phase, 'error')
  assert.equal((await manager.stop()).phase, 'error')
  assert.equal(spawnCalls.length, 1)
})

test('an early serve-child exit is reported and stop resolves without a live handle', async () => {
  const { manager, spawnCalls } = makeManager({
    onSpawn: ({ args, child }) => {
      setImmediate(() => {
        if (args[1] === 'inspect') {
          child.send(inspectResult)
          child.close(0)
        } else {
          child.close(1)
        }
      })
    },
  })
  await assert.rejects(manager.start(), { code: 'backend_start_failed' })
  assert.equal(spawnCalls.length, 2)
  assert.equal(manager.status.phase, 'error')
  assert.equal((await manager.stop()).phase, 'error')
})

test('synchronous inspect close is observed before waiting for protocol output', async () => {
  const { manager, spawnCalls } = makeManager({
    onSpawn: ({ args, child }) => {
      if (args[1] === 'inspect') child.close(1)
    },
  })
  await assert.rejects(manager.start(), { code: 'inspect_failed' })
  assert.equal(spawnCalls.length, 1)
  assert.equal(manager.status.phase, 'error')
  assert.equal((await manager.stop()).phase, 'error')
})

test('invalid protocol after ready stops the same owned child and blocks a second spawn', async () => {
  const { manager, spawnCalls } = makeManager({
    onSpawn: ({ args, child }) => {
      setImmediate(() => {
        if (args[1] === 'inspect') {
          child.send(inspectResult)
          child.close(0)
        } else {
          child.send({ protocol: 1, type: 'starting', nonce: 'ab'.repeat(16), pid: child.pid })
        }
      })
    },
  })

  const startPromise = manager.start()
  await waitFor(() => spawnCalls.length === 2 && manager._protocolState.started)
  const child = spawnCalls[1].child
  child.send({
    protocol: 1, type: 'ready', nonce: 'ab'.repeat(16), pid: child.pid,
    host: '127.0.0.1', port: 8791, origin: 'http://127.0.0.1:8791',
  })
  await startPromise
  assert.equal(manager.status.phase, 'ready')

  child.stdout.write('unexpected raw child output\n')
  await waitFor(() => manager.status.phase === 'stopping')
  assert.equal(manager.status.errorCode, 'invalid_json')
  await assert.rejects(manager.start(), { code: 'backend_owned_process_alive' })
  assert.equal(spawnCalls.length, 2)

  const stopPromise = assert.rejects(manager.stop(), { code: 'stop_unconfirmed' })
  child.close(0)
  await stopPromise
  assert.equal(manager.status.phase, 'error')
  assert.equal(manager.status.errorCode, 'stop_unconfirmed')
  assert.equal(spawnCalls.length, 2)
})
