const test = require('node:test')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const { createWorkspaceOpener } = require('../src/workspace-window')

function deferred() {
  let resolve
  let reject
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise
    reject = rejectPromise
  })
  return { promise, resolve, reject }
}

class FakeWindow extends EventEmitter {
  constructor() {
    super()
    this.destroyed = false
    this.load = deferred()
    this.loadCalls = 0
    this.showCalls = 0
    this.focusCalls = 0
    this.closeCalls = 0
  }

  isDestroyed() { return this.destroyed }

  loadURL(origin) {
    this.origin = origin
    this.loadCalls += 1
    return this.load.promise
  }

  show() { this.showCalls += 1 }

  focus() { this.focusCalls += 1 }

  close() {
    this.closeCalls += 1
    this.destroy()
  }

  destroy() {
    if (this.destroyed) return
    this.destroyed = true
    this.emit('closed')
  }
}

function createHarness({ phase = 'ready', origin = 'http://127.0.0.1:8000', allowed = true } = {}) {
  const windows = []
  const opener = createWorkspaceOpener({
    getStatus: () => ({ phase, origin }),
    isAllowedNavigation: (url, base) => allowed && url === base,
    createWindow: () => {
      const window = new FakeWindow()
      windows.push(window)
      return window
    },
  })
  return { opener, windows }
}

test('loadURL completion gates success, concurrent opens share one load, and later opens reuse it', async () => {
  const { opener, windows } = createHarness()
  const first = opener.open()
  let firstSettled = false
  first.then(() => { firstSettled = true })
  const duplicate = opener.open()

  await Promise.resolve()
  assert.equal(windows.length, 1)
  assert.equal(windows[0].loadCalls, 1)
  assert.equal(firstSettled, false, 'the host must not report opened before loadURL settles')
  assert.equal(windows[0].origin, 'http://127.0.0.1:8000')

  windows[0].emit('ready-to-show')
  assert.equal(windows[0].showCalls, 1)
  windows[0].load.resolve()
  assert.deepEqual(await first, { opened: true, reused: false })
  assert.deepEqual(await duplicate, { opened: true, reused: true })
  assert.equal(windows[0].focusCalls, 1)

  assert.deepEqual(await opener.open(), { opened: true, reused: true })
  assert.equal(windows.length, 1)
  assert.equal(windows[0].loadCalls, 1)
  assert.equal(windows[0].showCalls, 2)
  assert.equal(windows[0].focusCalls, 2)
})

test('a rejected load is reported, its window is closed, and a later attempt can retry', async () => {
  const { opener, windows } = createHarness()
  const failedOpening = opener.open()
  await Promise.resolve()
  windows[0].load.reject(new Error('fixture-only navigation failure'))

  assert.deepEqual(await failedOpening, { opened: false, reason: 'load_failed' })
  assert.equal(windows[0].closeCalls, 1)
  assert.equal(windows[0].isDestroyed(), true)

  const retry = opener.open()
  await Promise.resolve()
  assert.equal(windows.length, 2)
  windows[1].load.resolve()
  assert.deepEqual(await retry, { opened: true, reused: false })
  assert.equal(windows[1].focusCalls, 1)
})

test('a stale window rejection cannot close or clear a newer workspace window', async () => {
  const { opener, windows } = createHarness()
  const oldOpening = opener.open()
  await Promise.resolve()
  const oldWindow = windows[0]
  oldWindow.destroy()

  const newOpening = opener.open()
  await Promise.resolve()
  const newWindow = windows[1]
  assert.ok(newWindow)

  oldWindow.load.reject(new Error('fixture-only stale navigation failure'))
  assert.deepEqual(await oldOpening, { opened: false, reason: 'load_failed' })
  assert.equal(newWindow.closeCalls, 0)
  assert.equal(newWindow.isDestroyed(), false)

  newWindow.load.resolve()
  assert.deepEqual(await newOpening, { opened: true, reused: false })
  assert.equal(newWindow.closeCalls, 0)
  assert.equal(newWindow.focusCalls, 1)
})

test('opening is rejected without creating a window when the backend or origin is not allowed', async () => {
  const notReady = createHarness({ phase: 'starting' })
  assert.deepEqual(await notReady.opener.open(), { opened: false, reason: 'backend_not_ready' })
  assert.equal(notReady.windows.length, 0)

  const invalidOrigin = createHarness({ allowed: false })
  assert.deepEqual(await invalidOrigin.opener.open(), { opened: false, reason: 'invalid_origin' })
  assert.equal(invalidOrigin.windows.length, 0)
})
