import { MobileApiError, requestMobileApi } from './http'
import { MOBILE_INBOX_SUBMIT_TIMEOUT_MS } from './http'
import type { MobileNotebookReceiptEndpoint, MobileNotebookRevisionEndpoint, MobileReadEndpoint, MobileRequest } from './http'
import type { NotebookWire } from './notebook-types'
import type { InboxConnectionContext, InboxDraftStatus, InboxOptions, InboxReceipt, InboxSubmissionRequest } from './inbox-types'
import { normalizeMobileServerOrigin } from './origin'
import {
  readMobileSettings,
  writeMobileSettings,
  forgetMobileSettings,
  type MobileConnectionSettings
} from './settings'

interface ConnectResponse {
  server_id: string
  protocol_version: number
  access_token: string
  expires_at: string
}

interface SessionResponse {
  server_id: string
  protocol_version: number
  expires_at: string
}

interface DisconnectResponse {
  disconnected: boolean
}

interface InMemorySession {
  origin: string
  serverId: string
  token: string
  expiresAt: string
}

type MobileOperationKind = 'connect' | 'check' | 'disconnect' | 'forget' | 'trip_list' | 'snapshot_download' | 'notebook_backup' | 'inbox_transfer' | 'online_workbench'

let activeSession: InMemorySession | null = null
let sessionGeneration = 0
let operationSequence = 0
let currentOperation: { id: number; kind: MobileOperationKind } | null = null
let settingsMutationQueue: Promise<void> = Promise.resolve()

export interface ConnectedMobileReadContext {
  server_id: string
  isSessionCurrent: () => boolean
  request<T>(endpoint: MobileReadEndpoint, request: Omit<MobileRequest, 'bearerToken' | 'method'> & { method: 'GET' }): Promise<T>
}

export interface ConnectedNotebookBackupContext {
  server_id: string
  isSessionCurrent: () => boolean
  postRevision<T>(tripId: string, notebookId: string, revision: number, wire: NotebookWire): Promise<T>
  getReceipt<T>(tripId: string, notebookId: string, revision: number): Promise<T>
}

function beginOperation(kind: MobileOperationKind, supersedePending = false): number {
  if (currentOperation && !supersedePending) {
    throw new MobileApiError('另一项连接操作仍在进行，请稍后重试', undefined, 'mobile_operation_in_progress')
  }
  const id = ++operationSequence
  currentOperation = { id, kind }
  return id
}

function assertCurrentOperation(id: number): void {
  if (currentOperation?.id !== id) {
    throw new MobileApiError('本次结果已被更新的本地操作取代，旧结果未应用', undefined, 'mobile_operation_superseded')
  }
}

function finishOperation(id: number): void {
  if (currentOperation?.id === id) currentOperation = null
}

function enqueueSettingsMutation(mutation: () => Promise<void>): Promise<void> {
  const queued = settingsMutationQueue.then(mutation)
  settingsMutationQueue = queued.then(() => undefined, () => undefined)
  return queued
}

async function revokeUnadoptedSession(origin: string, token: string): Promise<void> {
  try {
    await requestMobileApi<DisconnectResponse>(origin, '/api/mobile/disconnect', {
      method: 'POST',
      bearerToken: token
    })
  } catch { /* A server-side token will expire normally if best-effort revoke fails. */ }
}

function validateSessionResponse(response: SessionResponse, expectedServerId: string): void {
  if (
    response.protocol_version !== 1 ||
    response.server_id !== expectedServerId ||
    !Number.isFinite(Date.parse(response.expires_at)) ||
    Date.parse(response.expires_at) <= Date.now()
  ) {
    throw new MobileApiError('电脑身份或连接有效期不匹配，已保留原电脑设置', undefined, 'mobile_server_mismatch')
  }
}

export async function readStoredComputer(): Promise<MobileConnectionSettings | null> {
  return readMobileSettings()
}

export function hasActiveMobileSession(): boolean {
  return activeSession !== null && Date.parse(activeSession.expiresAt) > Date.now()
}

export async function connectToComputer(
  rawOrigin: string,
  password: string
): Promise<MobileConnectionSettings> {
  const origin = normalizeMobileServerOrigin(rawOrigin)
  if (!password || !password.trim()) throw new Error('请输入电脑端共享密码')
  const operationId = beginOperation('connect')
  try {
    const previous = await readMobileSettings()
    assertCurrentOperation(operationId)
    const response = await requestMobileApi<ConnectResponse>(origin, '/api/mobile/connect', {
      method: 'POST',
      body: {
        password,
        ...(previous?.server_id && { expected_server_id: previous.server_id })
      }
    })

    try { assertCurrentOperation(operationId) }
    catch (error) {
      if (response?.access_token) await revokeUnadoptedSession(origin, response.access_token)
      throw error
    }
    if (
      !response ||
      typeof response.server_id !== 'string' || !response.server_id ||
      response.protocol_version !== 1 ||
      typeof response.access_token !== 'string' || !response.access_token ||
      !Number.isFinite(Date.parse(response.expires_at)) || Date.parse(response.expires_at) <= Date.now()
    ) {
      throw new MobileApiError('电脑返回了不兼容或已过期的连接信息', undefined, 'mobile_protocol_invalid')
    }
    if (previous?.server_id && response.server_id !== previous.server_id) {
      await revokeUnadoptedSession(origin, response.access_token)
      throw new MobileApiError('这不是已记住的电脑。若要切换电脑，请先明确执行“忘记电脑”', 409, 'mobile_server_mismatch')
    }

    const settings: MobileConnectionSettings = {
      schema_version: 1,
      server_origin: origin,
      server_id: response.server_id,
      connected_at: new Date().toISOString()
    }

    try {
      await enqueueSettingsMutation(async () => {
        assertCurrentOperation(operationId)
        await writeMobileSettings(settings)
      })
      assertCurrentOperation(operationId)
    } catch (error) {
      await revokeUnadoptedSession(origin, response.access_token)
      if (error instanceof MobileApiError && error.code === 'mobile_operation_superseded') throw error
      throw new MobileApiError('电脑已验证，但本地连接设置未能保存；请重试')
    }

    activeSession = {
      origin,
      serverId: response.server_id,
      token: response.access_token,
      expiresAt: response.expires_at
    }
    sessionGeneration += 1
    return settings
  } finally {
    finishOperation(operationId)
  }
}

export async function checkComputerConnection(): Promise<SessionResponse> {
  const operationId = beginOperation('check')
  try {
    const session = activeSession
    if (!session) {
      throw new MobileApiError('请重新输入电脑端共享密码以建立连接', undefined, 'mobile_reauth_required')
    }
    if (Date.parse(session.expiresAt) <= Date.now()) {
      activeSession = null
      sessionGeneration += 1
      throw new MobileApiError('连接已过期，请重新输入密码连接电脑', undefined, 'mobile_session_invalid')
    }

    const response = await requestMobileApi<SessionResponse>(session.origin, '/api/mobile/session', {
      method: 'GET',
      bearerToken: session.token
    })
    assertCurrentOperation(operationId)
    validateSessionResponse(response, session.serverId)
    return response
  } catch (error) {
    if (currentOperation?.id === operationId && error instanceof MobileApiError && (
      error.code === 'mobile_session_invalid' ||
      error.code === 'mobile_server_mismatch' ||
      error.status === 401
    )) {
      activeSession = null
      sessionGeneration += 1
    }
    throw error
  } finally {
    finishOperation(operationId)
  }
}

/**
 * Fence the explicit online-workbench launch to the currently active M0 session.
 * Only a fixed root URL is handed to the caller; the memory bearer never escapes.
 * The caller's launch promise must settle when the system browser accepts the open,
 * not when the browser later closes.
 */
export async function withOnlineWorkbench<T>(launch: (url: string, assertCurrent: () => void) => Promise<T>): Promise<T> {
  const operationId = beginOperation('online_workbench')
  const session = activeSession
  if (!session) {
    finishOperation(operationId)
    throw new MobileApiError('请先连接并核对已记住的电脑，再打开在线工作台', undefined, 'mobile_reauth_required')
  }
  if (Date.parse(session.expiresAt) <= Date.now()) {
    activeSession = null
    sessionGeneration += 1
    finishOperation(operationId)
    throw new MobileApiError('连接已过期，请重新输入密码连接电脑', undefined, 'mobile_session_invalid')
  }

  const generation = sessionGeneration
  const isSessionCurrent = (): boolean =>
    currentOperation?.id === operationId &&
    activeSession === session &&
    sessionGeneration === generation &&
    Date.parse(session.expiresAt) > Date.now()
  const assertSessionCurrent = (): void => {
    assertCurrentOperation(operationId)
    if (!isSessionCurrent()) throw supersededRead()
  }

  try {
    const response = await requestMobileApi<SessionResponse>(session.origin, '/api/mobile/session', {
      method: 'GET',
      bearerToken: session.token
    })
    assertSessionCurrent()
    validateSessionResponse(response, session.serverId)
    assertSessionCurrent()
    return await launch(`${session.origin}/`, assertSessionCurrent)
  } catch (error) {
    if (
      currentOperation?.id === operationId &&
      error instanceof MobileApiError &&
      (error.code === 'mobile_session_invalid' || error.code === 'mobile_server_mismatch' || error.status === 401)
    ) {
      activeSession = null
      sessionGeneration += 1
    }
    throw error
  } finally {
    finishOperation(operationId)
  }
}

export async function disconnectFromComputer(): Promise<void> {
  const operationId = beginOperation('disconnect')
  try {
    const session = activeSession
    if (!session) throw new MobileApiError('当前没有可撤销的运行中连接；重新连接后可执行断开')
    const response = await requestMobileApi<DisconnectResponse>(session.origin, '/api/mobile/disconnect', {
      method: 'POST',
      bearerToken: session.token
    })
    assertCurrentOperation(operationId)
    if (response?.disconnected !== true) throw new MobileApiError('电脑没有确认撤销本次连接')
    activeSession = null
    sessionGeneration += 1
  } catch (error) {
    if (currentOperation?.id === operationId && error instanceof MobileApiError && (error.status === 401 || error.code === 'mobile_session_invalid')) {
      activeSession = null
      sessionGeneration += 1
    }
    throw error
  } finally {
    finishOperation(operationId)
  }
}

export async function forgetComputer(): Promise<void> {
  // Forget is an explicit new local intent and supersedes any late network response.
  const operationId = beginOperation('forget', true)
  try {
    await enqueueSettingsMutation(async () => {
      assertCurrentOperation(operationId)
      await forgetMobileSettings()
    })
    assertCurrentOperation(operationId)
    activeSession = null
    sessionGeneration += 1
  } finally {
    finishOperation(operationId)
  }
}

/** The view can issue only fixed M1 read endpoints; the memory bearer never escapes this closure. */
export async function withConnectedMobileRead<T>(
  kind: 'trip_list' | 'snapshot_download',
  work: (connection: ConnectedMobileReadContext) => Promise<T>
): Promise<T> {
  const operationId = beginOperation(kind)
  const session = activeSession
  if (!session) {
    finishOperation(operationId)
    throw new MobileApiError('请重新输入电脑端共享密码以建立连接', undefined, 'mobile_reauth_required')
  }
  if (Date.parse(session.expiresAt) <= Date.now()) {
    activeSession = null
    sessionGeneration += 1
    finishOperation(operationId)
    throw new MobileApiError('连接已过期，请重新输入密码连接电脑', undefined, 'mobile_session_invalid')
  }

  const generation = sessionGeneration
  const isSessionCurrent = (): boolean =>
    currentOperation?.id === operationId &&
    activeSession === session &&
    sessionGeneration === generation &&
    Date.parse(session.expiresAt) > Date.now()

  try {
    const context: ConnectedMobileReadContext = {
      server_id: session.serverId,
      isSessionCurrent,
      request: async <TResponse>(endpoint: MobileReadEndpoint, request: Omit<MobileRequest, 'bearerToken' | 'method'> & { method: 'GET' }): Promise<TResponse> => {
        if (!isSessionCurrent()) throw supersededRead()
        try {
          const response = await requestMobileApi<TResponse>(session.origin, endpoint, {
            ...request,
            bearerToken: session.token
          })
          if (!isSessionCurrent()) throw supersededRead()
          return response
        } catch (error) {
          if (isSessionCurrent() && isInvalidSession(error)) {
            activeSession = null
            sessionGeneration += 1
          }
          throw error
        }
      }
    }
    const result = await work(context)
    if (!isSessionCurrent()) throw supersededRead()
    return result
  } finally {
    finishOperation(operationId)
  }
}

/** Separate from the GET-only M1 reader; exposes only the frozen M2 backup routes. */
export async function withConnectedNotebookBackup<T>(
  work: (connection: ConnectedNotebookBackupContext) => Promise<T>
): Promise<T> {
  const operationId = beginOperation('notebook_backup')
  const session = activeSession
  if (!session) {
    finishOperation(operationId)
    throw new MobileApiError('请重新输入电脑端共享密码以建立连接', undefined, 'mobile_reauth_required')
  }
  if (Date.parse(session.expiresAt) <= Date.now()) {
    activeSession = null
    sessionGeneration += 1
    finishOperation(operationId)
    throw new MobileApiError('连接已过期，请重新输入密码连接电脑', undefined, 'mobile_session_invalid')
  }

  const generation = sessionGeneration
  const isSessionCurrent = (): boolean =>
    currentOperation?.id === operationId &&
    activeSession === session &&
    sessionGeneration === generation &&
    Date.parse(session.expiresAt) > Date.now()

  const validateRouteIdentity = (tripId: string, notebookId: string, revision: number): void => {
    if (!isUuid(tripId) || !isUuid(notebookId) || !Number.isSafeInteger(revision) || revision < 1) {
      throw new MobileApiError('个人记录备份请求格式无效', undefined, 'mobile_notebook_invalid')
    }
  }
  const send = async <TResponse>(
    endpoint: MobileNotebookRevisionEndpoint | MobileNotebookReceiptEndpoint,
    method: 'GET' | 'POST',
    body?: NotebookWire
  ): Promise<TResponse> => {
    if (!isSessionCurrent()) throw supersededRead()
    try {
      const response = await requestMobileApi<TResponse>(session.origin, endpoint, {
        method,
        ...(body && { body: body as unknown as Record<string, unknown> }),
        bearerToken: session.token
      })
      if (!isSessionCurrent()) throw supersededRead()
      return response
    } catch (error) {
      if (isSessionCurrent() && isInvalidSession(error)) {
        activeSession = null
        sessionGeneration += 1
      }
      throw error
    }
  }

  try {
    const context: ConnectedNotebookBackupContext = {
      server_id: session.serverId,
      isSessionCurrent,
      postRevision: <TResponse>(tripId: string, notebookId: string, revision: number, wire: NotebookWire): Promise<TResponse> => {
        validateRouteIdentity(tripId, notebookId, revision)
        const endpoint = `/api/mobile/trips/${encodeURIComponent(tripId)}/notebooks/${encodeURIComponent(notebookId)}/revisions/${revision}` as MobileNotebookRevisionEndpoint
        return send<TResponse>(endpoint, 'POST', wire)
      },
      getReceipt: <TResponse>(tripId: string, notebookId: string, revision: number): Promise<TResponse> => {
        validateRouteIdentity(tripId, notebookId, revision)
        const endpoint = `/api/mobile/trips/${encodeURIComponent(tripId)}/notebooks/${encodeURIComponent(notebookId)}/revisions/${revision}/receipt` as MobileNotebookReceiptEndpoint
        return send<TResponse>(endpoint, 'GET')
      }
    }
    const result = await work(context)
    if (!isSessionCurrent()) throw supersededRead()
    return result
  } finally {
    finishOperation(operationId)
  }
}

/** M3-only fixed routes; the bearer stays inside this session-fenced closure. */
export async function withConnectedInbox<T>(
  work: (connection: InboxConnectionContext) => Promise<T>
): Promise<T> {
  const operationId = beginOperation('inbox_transfer')
  const session = activeSession
  if (!session) {
    finishOperation(operationId)
    throw new MobileApiError('请重新输入电脑端共享密码以建立连接', undefined, 'mobile_reauth_required')
  }
  if (Date.parse(session.expiresAt) <= Date.now()) {
    activeSession = null
    sessionGeneration += 1
    finishOperation(operationId)
    throw new MobileApiError('连接已过期，请重新输入密码连接电脑', undefined, 'mobile_session_invalid')
  }

  const generation = sessionGeneration
  const isSessionCurrent = (): boolean =>
    currentOperation?.id === operationId &&
    activeSession === session &&
    sessionGeneration === generation &&
    Date.parse(session.expiresAt) > Date.now()

  const send = async <TResponse>(
    endpoint: '/api/mobile/inbox/options' | `/api/mobile/inbox/drafts/${string}` | `/api/mobile/inbox/drafts/${string}/receipt` | `/api/mobile/inbox/drafts/${string}/status`,
    method: 'GET' | 'POST',
    body?: Record<string, unknown>,
    timeoutMs?: number
  ): Promise<TResponse> => {
    if (!isSessionCurrent()) throw supersededRead()
    try {
      const response = await requestMobileApi<TResponse>(session.origin, endpoint, {
        method,
        ...(body && { body }),
        ...(timeoutMs && { timeoutMs }),
        bearerToken: session.token
      })
      if (!isSessionCurrent()) throw supersededRead()
      return response
    } catch (error) {
      if (isSessionCurrent() && isInvalidSession(error)) {
        activeSession = null
        sessionGeneration += 1
      }
      throw error
    }
  }

  const validateDraftIdentity = (draftId: string): void => {
    if (!isUuid(draftId)) throw new MobileApiError('本机草稿身份无效，已保留原资料', undefined, 'mobile_inbox_invalid')
  }

  try {
    const context: InboxConnectionContext = {
      server_id: session.serverId,
      isSessionCurrent,
      getOptions: () => send<InboxOptions>('/api/mobile/inbox/options', 'GET'),
      submitDraft: (draftId: string, request: InboxSubmissionRequest): Promise<InboxReceipt> => {
        validateDraftIdentity(draftId)
        const endpoint = `/api/mobile/inbox/drafts/${encodeURIComponent(draftId)}` as const
        return send<InboxReceipt>(endpoint, 'POST', request as unknown as Record<string, unknown>, MOBILE_INBOX_SUBMIT_TIMEOUT_MS)
      },
      getReceipt: (draftId: string): Promise<InboxReceipt> => {
        validateDraftIdentity(draftId)
        const endpoint = `/api/mobile/inbox/drafts/${encodeURIComponent(draftId)}/receipt` as const
        return send<InboxReceipt>(endpoint, 'GET')
      },
      getStatus: (draftId: string): Promise<InboxDraftStatus> => {
        validateDraftIdentity(draftId)
        const endpoint = `/api/mobile/inbox/drafts/${encodeURIComponent(draftId)}/status` as const
        return send<InboxDraftStatus>(endpoint, 'GET')
      }
    }
    const result = await work(context)
    if (!isSessionCurrent()) throw supersededRead()
    return result
  } finally {
    finishOperation(operationId)
  }
}

function isInvalidSession(error: unknown): boolean {
  return error instanceof MobileApiError && (error.code === 'mobile_session_invalid' || error.status === 401)
}

function supersededRead(): MobileApiError {
  return new MobileApiError('电脑连接已变化，本次读取未标记为已完成', undefined, 'mobile_operation_superseded')
}

function isUuid(value: string): boolean {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)
}
