import assert from 'node:assert/strict'
import { readdir, readFile } from 'node:fs/promises'
import test from 'node:test'
import {
  abortableDelay,
  classifyPlanningCapability,
  parsePlanningRequestDTO,
  PlanningRequestRecoveryService,
  pollPlanningRequest,
} from '../src/services/planning-request-recovery.ts'
import { PLANNING_REQUEST_PENDING_STORAGE_KEY } from '../src/planning/planning-request-store.ts'

const body = Object.freeze({
  city: '杭州',
  start_date: '2026-11-01',
  end_date: '2026-11-01',
  travel_days: 1,
  transportation: '公共交通',
  accommodation: '经济型酒店',
  preferences: Object.freeze(['历史文化', '美食']),
  free_text_input: '仅内存中的额外要求',
})

function dto(overrides = {}) {
  return {
    schema_version: 1,
    request_id: 'request-1',
    job_id: 'job-1',
    status: 'queued',
    server_id: 'server-1',
    request_hash: 'a'.repeat(64),
    request_summary: {
      city: '杭州',
      start_date: '2026-11-01',
      end_date: '2026-11-01',
      travel_days: 1,
      transportation: '公共交通',
      accommodation: '经济型酒店',
      preferences: ['历史文化', '美食'],
    },
    planning_run_id: null,
    trip_id: null,
    trip_version_id: null,
    version_no: null,
    result_available: false,
    error_code: null,
    created_at: '2026-10-24T00:00:00Z',
    updated_at: '2026-10-24T00:00:00Z',
    started_at: null,
    finished_at: null,
    ...overrides,
  }
}

class MemoryStorage {
  values = new Map()
  failGet = false
  failSet = false
  failRemove = false

  getItem(key) {
    if (this.failGet) throw new Error('storage read denied')
    return this.values.get(key) ?? null
  }

  setItem(key, value) {
    if (this.failSet) throw new Error('storage quota')
    this.values.set(key, value)
  }

  removeItem(key) {
    if (this.failRemove) throw new Error('storage remove denied')
    this.values.delete(key)
  }
}

function makeService({ storage = new MemoryStorage(), health, api = {}, key = 'trip-plan-test-key' } = {}) {
  const calls = { health: 0, create: [], byKey: [], byId: [], recent: 0, result: 0, legacy: 0 }
  const defaults = {
    healthCheck: async () => health ?? { status: 'ok', service: 'trip-planner', version: 'test', capabilities: { trip_plan_async: true } },
    createPlanningRequest: async () => dto(),
    getPlanningRequestByKey: async () => dto(),
    getPlanningRequest: async () => dto(),
    listRecentPlanningRequests: async limit => {
      return { schema_version: 1, requests: [dto()], limit }
    },
    getPlanningRequestResult: async () => ({ success: true, message: 'ok', trip_id: 'trip-1', data: {} }),
    generateTripPlan: async requestBody => ({ success: true, message: requestBody.city }),
  }
  const implementation = { ...defaults, ...api }
  const observedApi = {
    healthCheck: async (...args) => { calls.health += 1; return implementation.healthCheck(...args) },
    createPlanningRequest: async (requestBody, requestKey) => {
      calls.create.push({ body: structuredClone(requestBody), key: requestKey })
      return implementation.createPlanningRequest(requestBody, requestKey)
    },
    getPlanningRequestByKey: async requestKey => {
      calls.byKey.push(requestKey)
      return implementation.getPlanningRequestByKey(requestKey)
    },
    getPlanningRequest: async requestId => {
      calls.byId.push(requestId)
      return implementation.getPlanningRequest(requestId)
    },
    listRecentPlanningRequests: async limit => {
      calls.recent += 1
      return implementation.listRecentPlanningRequests(limit)
    },
    getPlanningRequestResult: async requestId => {
      calls.result += 1
      return implementation.getPlanningRequestResult(requestId)
    },
    generateTripPlan: async requestBody => {
      calls.legacy += 1
      return implementation.generateTripPlan(requestBody)
    },
  }
  const service = new PlanningRequestRecoveryService({
    api: observedApi,
    storage,
    createKey: () => typeof key === 'function' ? key() : key,
    now: () => new Date('2026-10-24T12:00:00Z'),
  })
  return { service, storage, calls }
}

function readStored(storage) {
  return JSON.parse(storage.getItem(PLANNING_REQUEST_PENDING_STORAGE_KEY))
}

test('capability is fail-closed: valid missing field is legacy; invalid and non-boolean values are unknown', () => {
  const base = { status: 'ok', service: 'trip-planner', version: '1', capabilities: {} }
  assert.equal(classifyPlanningCapability(base), 'legacy')
  assert.equal(classifyPlanningCapability({ status: 'ok', service: 'trip-planner', version: 'old' }), 'legacy')
  assert.equal(classifyPlanningCapability({ ...base, capabilities: { trip_plan_async: true } }), 'async')
  assert.equal(classifyPlanningCapability({ ...base, capabilities: { trip_plan_async: false } }), 'disabled')
  assert.equal(classifyPlanningCapability({ ...base, capabilities: { trip_plan_async: null } }), 'unknown')
  assert.equal(classifyPlanningCapability({ ...base, capabilities: null }), 'unknown')
  assert.equal(classifyPlanningCapability({ ...base, status: 'unhealthy' }), 'unknown')
  assert.equal(classifyPlanningCapability({ status: 'ok' }), 'unknown')
})

test('lost POST response is recovered by its original key after a new service instance loads localStorage', async () => {
  const storage = new MemoryStorage()
  let accepted
  let createCount = 0
  const first = makeService({
    storage,
    api: {
      createPlanningRequest: async (requestBody, key) => {
        createCount += 1
        accepted = dto()
        assert.equal(key, 'trip-plan-test-key')
        assert.equal(requestBody.free_text_input, body.free_text_input)
        throw new Error('connection closed after server accepted the request')
      },
    },
  })

  await assert.rejects(first.service.start(body), error => error.code === 'outcome_unknown')
  const saved = readStored(storage)
  assert.equal(saved.key, 'trip-plan-test-key')
  assert.equal(saved.request_id, null)
  assert.equal(saved.server_id, null)
  assert.equal(saved.request_summary.city, '杭州')
  assert.equal(JSON.stringify(saved).includes('仅内存'), false)
  assert.equal(Object.hasOwn(saved, 'free_text_input'), false)

  const refreshed = makeService({
    storage,
    api: {
      getPlanningRequestByKey: async key => {
        assert.equal(key, 'trip-plan-test-key')
        return accepted
      },
    },
  })
  const recovery = await refreshed.service.recoverPending()
  assert.equal(recovery.kind, 'request')
  assert.equal(recovery.request.request_id, 'request-1')
  assert.equal(recovery.persistence, 'saved')
  assert.equal(refreshed.calls.create.length, 0, 'refresh must query, never replay POST')
  assert.equal(refreshed.calls.byKey.length, 1)
  assert.equal(createCount, 1)
  assert.equal(readStored(storage).request_id, 'request-1')
})

test('401 and network-unknown after async POST preserve the key and never fall back to legacy or a new key', async () => {
  for (const failure of [
    new Error('network down'),
    Object.assign(new Error('unauthorized'), { response: { status: 401 } }),
  ]) {
    const { service, storage, calls } = makeService({ api: { createPlanningRequest: async () => { throw failure } } })
    await assert.rejects(service.start(body), error => error.code === 'outcome_unknown')
    assert.equal(calls.legacy, 0)
    assert.equal(calls.create.length, 1)
    const priorKey = readStored(storage).key
    await assert.rejects(service.start({ ...body, city: '苏州' }), error => error.code === 'pending_exists')
    assert.equal(readStored(storage).key, priorKey)
    assert.equal(calls.create.length, 1)
  }
})

test('old valid service selects the unchanged synchronous endpoint only before any async request is sent', async () => {
  const { service, storage, calls } = makeService({ health: { status: 'ok', service: 'trip-planner', version: 'old', capabilities: {} } })
  const result = await service.start(body)
  assert.equal(result.mode, 'legacy')
  assert.equal(result.result.message, '杭州')
  assert.equal(calls.legacy, 1)
  assert.equal(calls.create.length, 0)
  assert.equal(storage.getItem(PLANNING_REQUEST_PENDING_STORAGE_KEY), null)
})

test('health errors, malformed health, and disabled worker never choose sync fallback', async () => {
  const throwing = makeService({ api: { healthCheck: async () => { throw new Error('offline') } } })
  await assert.rejects(throwing.service.start(body), error => error.code === 'capability_unknown')
  assert.equal(throwing.calls.legacy, 0)
  assert.equal(throwing.calls.create.length, 0)

  const malformed = makeService({ health: { status: 'ok', service: 'trip-planner', version: 'test', capabilities: { trip_plan_async: 'true' } } })
  await assert.rejects(malformed.service.start(body), error => error.code === 'capability_unknown')
  assert.equal(malformed.calls.legacy, 0)
  assert.equal(malformed.calls.create.length, 0)

  const disabled = makeService({ health: { status: 'ok', service: 'trip-planner', version: 'test', capabilities: { trip_plan_async: false } } })
  await assert.rejects(disabled.service.start(body), error => error.code === 'worker_disabled')
  assert.equal(disabled.calls.legacy, 0)
  assert.equal(disabled.calls.create.length, 0)
})

test('explicit retry uses the original frozen body and key; a conflict keeps the recovery marker', async () => {
  const storage = new MemoryStorage()
  const sent = []
  const { service, calls } = makeService({
    storage,
    api: {
      createPlanningRequest: async (requestBody, key) => {
        sent.push({ body: structuredClone(requestBody), key })
        if (sent.length === 1) throw new Error('lost response')
        const conflict = new Error('same key has another request hash')
        conflict.response = { status: 409 }
        throw conflict
      },
    },
  })
  await assert.rejects(service.start(body), error => error.code === 'outcome_unknown')
  await assert.rejects(service.start({ ...body, city: '苏州' }), error => error.code === 'pending_exists')
  await assert.rejects(service.retryOriginal(), error => error.code === 'conflict' && error.httpStatus === 409)
  assert.equal(sent.length, 2)
  assert.equal(sent[0].key, sent[1].key)
  assert.deepEqual(sent[0].body, sent[1].body)
  assert.equal(sent[1].body.city, '杭州')
  assert.equal(calls.legacy, 0)
  assert.equal(readStored(storage).key, sent[0].key)

  const reloaded = makeService({ storage })
  await assert.rejects(reloaded.service.retryOriginal(), error => error.code === 'original_body_unavailable')
})

test('custom preference strings and long known fields survive the bounded summary without new enum or per-field limits', async () => {
  const customBody = {
    ...body,
    city: '杭'.repeat(200),
    transportation: '自定义交通方式'.repeat(15),
    accommodation: '自定义住宿形式'.repeat(15),
    preferences: ['按用户措辞保存的偏好', '带无障碍设施'],
  }
  const { service, storage } = makeService({
    api: {
      createPlanningRequest: async requestBody => dto({
        request_summary: {
          city: requestBody.city,
          start_date: requestBody.start_date,
          end_date: requestBody.end_date,
          travel_days: requestBody.travel_days,
          transportation: requestBody.transportation,
          accommodation: requestBody.accommodation,
          preferences: requestBody.preferences,
        },
      }),
    },
  })
  await service.start(customBody)
  const saved = readStored(storage)
  assert.equal(saved.request_summary.city, customBody.city)
  assert.deepEqual(saved.request_summary.preferences, customBody.preferences)
  assert.equal(saved.request_summary.transportation, customBody.transportation)
  assert.equal(JSON.stringify(saved).includes(customBody.free_text_input), false)
})

test('polling rejects a terminal DTO from the wrong server and preserves the original marker', async () => {
  const { service, storage, calls } = makeService({
    api: {
      getPlanningRequest: async () => dto({ status: 'succeeded', result_available: true, server_id: 'different-server' }),
    },
  })
  await service.start(body)
  const before = readStored(storage)
  const updates = []
  const result = await service.pollPending(
    new AbortController().signal,
    request => updates.push(request),
    { delaysMs: [1], wait: async () => true },
  )
  assert.deepEqual(result, { kind: 'unknown', reason: 'server_mismatch' })
  assert.deepEqual(updates, [])
  assert.deepEqual(readStored(storage), before)
  assert.equal(calls.create.length, 1)
})

test('late key lookup after explicit abandon cannot publish over a newer request', async () => {
  const storage = new MemoryStorage()
  let resolveLookup
  let markLookupStarted
  const lookupStarted = new Promise(resolve => { markLookupStarted = resolve })
  let keyNumber = 0
  const { service } = makeService({
    storage,
    key: () => ['old-key', 'new-key'][keyNumber++],
    api: {
      createPlanningRequest: async (_requestBody, key) => {
        if (key === 'old-key') throw new Error('lost old response')
        return dto({ request_id: 'new-request', job_id: 'new-job', server_id: 'new-server' })
      },
      getPlanningRequestByKey: async () => {
        markLookupStarted()
        return new Promise(resolve => { resolveLookup = resolve })
      },
    },
  })
  await assert.rejects(service.start(body), error => error.code === 'outcome_unknown')
  const oldRecovery = service.recoverPending()
  await lookupStarted
  service.abandonPending('old-key', true)
  await service.start({ ...body, city: '苏州' })
  resolveLookup(dto({ request_id: 'old-request', job_id: 'old-job', server_id: 'old-server' }))
  const oldResult = await oldRecovery
  assert.equal(oldResult.kind, 'unknown')
  assert.equal(oldResult.reason, 'superseded')
  assert.equal(readStored(storage).key, 'new-key')
  assert.equal(readStored(storage).request_id, 'new-request')
})

test('late POST response after replacing intent is rejected and cannot overwrite the newer marker', async () => {
  const storage = new MemoryStorage()
  let resolveOldPost
  let markOldPostStarted
  const oldPostStarted = new Promise(resolve => { markOldPostStarted = resolve })
  let keyNumber = 0
  const { service } = makeService({
    storage,
    key: () => ['old-key', 'new-key'][keyNumber++],
    api: {
      createPlanningRequest: async (_requestBody, key) => {
        if (key === 'old-key') {
          markOldPostStarted()
          return new Promise(resolve => { resolveOldPost = resolve })
        }
        return dto({ request_id: 'new-request', job_id: 'new-job', server_id: 'new-server' })
      },
    },
  })
  const oldStart = service.start(body)
  await oldPostStarted
  service.abandonPending('old-key', true)
  await service.start({ ...body, city: '苏州' })
  resolveOldPost(dto({ request_id: 'old-request', job_id: 'old-job', server_id: 'old-server' }))
  await assert.rejects(oldStart, error => error.code === 'request_replaced')
  assert.equal(readStored(storage).key, 'new-key')
  assert.equal(readStored(storage).request_id, 'new-request')
})

test('route-leave signal ignores late POST and lookup replies without writing recovered state', async () => {
  const storage = new MemoryStorage()
  let resolvePost
  let resolveLookup
  let markPostStarted
  let markLookupStarted
  const postStarted = new Promise(resolve => { markPostStarted = resolve })
  const lookupStarted = new Promise(resolve => { markLookupStarted = resolve })
  const { service, calls } = makeService({
    storage,
    api: {
      createPlanningRequest: async () => {
        markPostStarted()
        return new Promise(resolve => { resolvePost = resolve })
      },
      getPlanningRequestByKey: async () => {
        markLookupStarted()
        return new Promise(resolve => { resolveLookup = resolve })
      },
    },
  })

  const startController = new AbortController()
  const start = service.start(body, startController.signal)
  await postStarted
  const markerBeforeLeave = readStored(storage)
  startController.abort()
  resolvePost(dto())
  await assert.rejects(start, error => error.code === 'aborted')
  assert.deepEqual(readStored(storage), markerBeforeLeave)

  const recoveryController = new AbortController()
  const recovery = service.recoverPending(recoveryController.signal)
  await lookupStarted
  recoveryController.abort()
  resolveLookup(dto())
  assert.deepEqual(await recovery, { kind: 'aborted' })
  assert.deepEqual(readStored(storage), markerBeforeLeave)
  assert.equal(calls.create.length, 1)
})

test('same-key replay refuses a changed server or request binding and retains the known marker', async () => {
  const storage = new MemoryStorage()
  let postCount = 0
  const { service } = makeService({
    storage,
    api: {
      createPlanningRequest: async () => {
        postCount += 1
        return postCount === 1 ? dto() : dto({ request_id: 'other-request', server_id: 'other-server' })
      },
    },
  })
  await service.start(body)
  const before = readStored(storage)
  await assert.rejects(service.retryOriginal(), error => error.code === 'outcome_unknown')
  assert.equal(postCount, 2)
  assert.deepEqual(readStored(storage), before)
})

test('storage read/write failures and unknown schemas stop before POST and preserve stored bytes', async () => {
  const unreadable = new MemoryStorage()
  unreadable.failGet = true
  const blockedRead = makeService({ storage: unreadable })
  await assert.rejects(blockedRead.service.start(body), error => error.code === 'storage_unavailable')
  assert.equal(blockedRead.calls.health, 0)
  assert.equal(blockedRead.calls.create.length, 0)

  const unwritable = new MemoryStorage()
  unwritable.failSet = true
  const blockedWrite = makeService({ storage: unwritable })
  await assert.rejects(blockedWrite.service.start(body), error => error.code === 'storage_unavailable')
  assert.equal(blockedWrite.calls.health, 1)
  assert.equal(blockedWrite.calls.create.length, 0)

  const unknownSchema = new MemoryStorage()
  const original = '{"schema_version":2,"key":"keep-me","future":"preserve"}'
  unknownSchema.setItem(PLANNING_REQUEST_PENDING_STORAGE_KEY, original)
  const preserved = makeService({ storage: unknownSchema })
  await assert.rejects(preserved.service.start(body), error => error.code === 'pending_unrecognized')
  assert.deepEqual(await preserved.service.recoverPending(), { kind: 'unrecognized', reason: 'unsupported_schema' })
  assert.equal(unknownSchema.getItem(PLANNING_REQUEST_PENDING_STORAGE_KEY), original)
  assert.equal(preserved.calls.health, 0)
  assert.equal(preserved.calls.create.length, 0)

  assert.deepEqual(preserved.service.prepareUnrecognizedMarkerDiscard(), { kind: 'ready', reason: 'unsupported_schema' })
  assert.throws(() => preserved.service.abandonUnrecognizedLocalMarker(false), error => error.code === 'confirmation_required')
  assert.equal(unknownSchema.getItem(PLANNING_REQUEST_PENDING_STORAGE_KEY), original)
  unknownSchema.setItem(PLANNING_REQUEST_PENDING_STORAGE_KEY, '{"schema_version":3,"key":"newer"}')
  assert.throws(() => preserved.service.abandonUnrecognizedLocalMarker(true), error => error.code === 'request_replaced')
  assert.equal(unknownSchema.getItem(PLANNING_REQUEST_PENDING_STORAGE_KEY), '{"schema_version":3,"key":"newer"}')

  const explicit = makeService({ storage: unknownSchema })
  assert.deepEqual(explicit.service.prepareUnrecognizedMarkerDiscard(), { kind: 'ready', reason: 'unsupported_schema' })
  explicit.service.abandonUnrecognizedLocalMarker(true)
  assert.equal(unknownSchema.getItem(PLANNING_REQUEST_PENDING_STORAGE_KEY), null)
  assert.equal(explicit.calls.health, 0)
  assert.equal(explicit.calls.create.length, 0)
})

test('normalized async request has a 32 KiB UTF-8 cap and public DTO parser rejects uncontracted fields', async () => {
  const tooLarge = makeService()
  await assert.rejects(tooLarge.service.start({ ...body, free_text_input: '界'.repeat(12_000) }), error => error.code === 'request_too_large')
  assert.equal(tooLarge.calls.health, 0)
  assert.equal(tooLarge.calls.create.length, 0)
  const valid = dto({ request_hash: 'a'.repeat(64) })
  assert.equal(parsePlanningRequestDTO(valid).request_id, 'request-1')
  assert.equal(parsePlanningRequestDTO({ ...valid, private_request_json: '{"free_text_input":"secret"}' }), null)
})

test('poll timers are cleared on abort and a late response cannot update state', async () => {
  const controller = new AbortController()
  let scheduledTimer
  let clearedTimer = false
  const delay = abortableDelay(10_000, controller.signal, {
    setTimeout: callback => { scheduledTimer = callback; return 42 },
    clearTimeout: timer => { clearedTimer = timer === 42 },
  })
  controller.abort()
  assert.equal(await delay, false)
  assert.equal(clearedTimer, true)
  assert.equal(typeof scheduledTimer, 'function')

  const secondController = new AbortController()
  let resolveRead
  let readStarted
  const started = new Promise(resolve => { readStarted = resolve })
  const updates = []
  const polling = pollPlanningRequest(
    'request-1',
    () => {
      readStarted()
      return new Promise(resolve => { resolveRead = resolve })
    },
    request => updates.push(request),
    secondController.signal,
    { delaysMs: [1], wait: async () => true, maxAttempts: 1 },
  )
  await started
  secondController.abort()
  resolveRead(dto())
  assert.deepEqual(await polling, { kind: 'aborted' })
  assert.deepEqual(updates, [])
})

test('polling stops as unknown after bounded network failures without creating a replacement request', async () => {
  let reads = 0
  const controller = new AbortController()
  const updates = []
  const result = await pollPlanningRequest(
    'request-1',
    async () => { reads += 1; throw new Error('disconnected') },
    request => updates.push(request),
    controller.signal,
    { delaysMs: [1, 2, 3, 4], wait: async () => true, maxAttempts: 4, maxConsecutiveFailures: 3 },
  )
  assert.deepEqual(result, { kind: 'unknown', reason: 'network' })
  assert.equal(reads, 3)
  assert.deepEqual(updates, [])
})

test('normal running work gets a bounded twenty-minute polling window without wall-clock waits', async () => {
  const { service, storage, calls } = makeService({
    api: { getPlanningRequest: async () => dto({ status: 'running', started_at: '2026-10-24T00:01:00Z' }) },
  })
  await service.start(body)
  const delays = []
  const updates = []
  const result = await service.pollPending(
    new AbortController().signal,
    request => updates.push(request.status),
    { wait: async milliseconds => { delays.push(milliseconds); return true } },
  )
  assert.deepEqual(result, { kind: 'unknown', reason: 'exhausted' })
  assert.equal(delays.length, 45)
  assert.equal(Math.max(...delays), 30_000)
  assert.ok(delays.reduce((sum, delay) => sum + delay, 0) >= 20 * 60 * 1000)
  assert.ok(updates.every(status => status === 'running'))
  assert.equal(readStored(storage).request_id, 'request-1')
  assert.equal(calls.create.length, 1)
})

test('recent list is read-only and never reconstructs a request from a changed form', async () => {
  const { service, storage, calls } = makeService()
  const requests = await service.recentRequests()
  assert.equal(requests[0].request_id, 'request-1')
  assert.equal(calls.recent, 1)
  assert.equal(calls.create.length, 0)
  assert.equal(storage.getItem(PLANNING_REQUEST_PENDING_STORAGE_KEY), null)
  await assert.rejects(service.resultFor(dto()), error => error.code === 'result_not_available')
  assert.equal(calls.result, 0)
})

test('all five M6 API wrappers use a 10s bound while legacy planning and shared defaults stay unchanged', async () => {
  const source = await readFile(new URL('../src/services/api.ts', import.meta.url), 'utf8')
  assert.match(source, /const PLANNING_REQUEST_TIMEOUT_MS = 10_000/)
  assert.match(source, /timeout: 120000/)
  assert.match(source, /timeout: 600000/)

  for (const name of [
    'createPlanningRequest',
    'getPlanningRequestByKey',
    'getPlanningRequest',
    'listRecentPlanningRequests',
    'getPlanningRequestResult',
  ]) {
    const functionBlock = source.match(new RegExp(
      `export async function ${name}\\b([\\s\\S]*?)(?=\\nexport (?:async )?function |\\nexport interface |$)`,
    ))?.[0]
    assert.ok(functionBlock, `expected ${name} wrapper`)
    assert.match(functionBlock, /timeout: PLANNING_REQUEST_TIMEOUT_MS/, `${name} must not inherit the shared 120s timeout`)
  }
})

test('planning recovery module construction is inert and M0-M4 source paths do not import it', async () => {
  const { service, calls } = makeService()
  assert.ok(service)
  assert.deepEqual(calls, { health: 0, create: [], byKey: [], byId: [], recent: 0, result: 0, legacy: 0 })

  const mobileHome = await readFile(new URL('../src/views/MobileHome.vue', import.meta.url), 'utf8')
  const sourceRoot = new URL('../src/mobile/', import.meta.url)
  const mobileFiles = await readdir(sourceRoot, { withFileTypes: true })
  assert.doesNotMatch(mobileHome, /planning-request-recovery/)
  for (const entry of mobileFiles.filter(item => item.isFile() && /\.(ts|vue)$/.test(item.name))) {
    const content = await readFile(new URL(`../src/mobile/${entry.name}`, import.meta.url), 'utf8')
    assert.doesNotMatch(content, /planning-request-recovery/)
  }
})
