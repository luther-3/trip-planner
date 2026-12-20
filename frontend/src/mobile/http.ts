import type { HttpOptions, HttpResponse } from '@capacitor/core'
import { normalizeMobileServerOrigin } from './origin'
import { mobilePlatform } from './platform'

export type MobileEndpoint =
  | '/api/mobile/connect'
  | '/api/mobile/session'
  | '/api/mobile/disconnect'
  | '/api/mobile/trips'
  | `/api/mobile/trips/${string}/versions/${string}/snapshot`
  | MobileNotebookRevisionEndpoint
  | MobileNotebookReceiptEndpoint
  | '/api/mobile/inbox/options'
  | `/api/mobile/inbox/drafts/${string}`
  | `/api/mobile/inbox/drafts/${string}/receipt`
  | `/api/mobile/inbox/drafts/${string}/status`
export type MobileReadEndpoint =
  | '/api/mobile/trips'
  | `/api/mobile/trips/${string}/versions/${string}/snapshot`
export type MobileNotebookRevisionEndpoint = `/api/mobile/trips/${string}/notebooks/${string}/revisions/${number}`
export type MobileNotebookReceiptEndpoint = `${MobileNotebookRevisionEndpoint}/receipt`
export type MobileMethod = 'GET' | 'POST'

export interface MobileRequest {
  method: MobileMethod
  body?: Record<string, unknown>
  bearerToken?: string
  params?: { offset: number; limit: number }
  /** Scoped override for bounded M3 image submission; all existing requests remain 10s. */
  timeoutMs?: number
}

export const MOBILE_HTTP_DEFAULT_TIMEOUT_MS = 10_000
export const MOBILE_INBOX_SUBMIT_TIMEOUT_MS = 60_000

export class MobileApiError extends Error {
  constructor(
    message: string,
    readonly status?: number,
    readonly code?: string
  ) {
    super(message)
    this.name = 'MobileApiError'
  }
}

/** Kept pure so redirect policy can be asserted without a native runtime. */
export function buildNativeHttpOptions(
  origin: string,
  endpoint: MobileEndpoint,
  request: MobileRequest
): HttpOptions {
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (request.body) headers['Content-Type'] = 'application/json'
  if (request.bearerToken) headers.Authorization = `Bearer ${request.bearerToken}`

  return {
    url: `${normalizeMobileServerOrigin(origin)}${endpoint}`,
    method: request.method,
    headers,
    ...(request.body && { data: request.body }),
    ...(request.params && { params: { offset: String(request.params.offset), limit: String(request.params.limit) } }),
    connectTimeout: request.timeoutMs ?? MOBILE_HTTP_DEFAULT_TIMEOUT_MS,
    readTimeout: request.timeoutMs ?? MOBILE_HTTP_DEFAULT_TIMEOUT_MS,
    // Native networking must return redirects to us rather than forward secrets.
    disableRedirects: true
  }
}

function parsePayload(value: unknown): unknown {
  if (typeof value !== 'string') return value
  try { return JSON.parse(value) as unknown }
  catch { return value }
}

function errorFromResponse(status: number, payload: unknown): MobileApiError {
  const record = payload && typeof payload === 'object' ? payload as Record<string, unknown> : {}
  const detail = record.detail && typeof record.detail === 'object'
    ? record.detail as Record<string, unknown>
    : {}
  const code = typeof detail.error_code === 'string'
    ? detail.error_code
    : typeof record.error_code === 'string' ? record.error_code : undefined

  const knownMessages: Record<string, string> = {
    mobile_disabled: '电脑端尚未启用移动连接',
    mobile_auth_failed: '共享密码不正确',
    mobile_session_invalid: '连接凭据已失效，请重新连接',
    mobile_server_mismatch: '电脑身份与已记住的电脑不一致；请先确认或忘记原电脑',
    mobile_rate_limited: '尝试次数过多，请稍后再试',
    mobile_snapshot_not_found: '电脑上的行程版本已不存在，请重新查看电脑行程',
    mobile_snapshot_invalid: '电脑返回的行程快照无效，原有离线行程未更改',
    mobile_snapshot_too_large: '这份行程超过2 MiB，无法下载到手机',
    mobile_notebook_too_large: '个人记录超过允许的大小，尚未备份',
    mobile_notebook_invalid: '电脑无法验证这份个人记录，手机上的记录仍保留',
    mobile_notebook_conflict: '电脑已有不同内容的同一笔记修订，请保留手机记录并检查连接',
    mobile_notebook_source_mismatch: '个人记录引用的行程来源已不匹配，手机记录仍保留',
    mobile_notebook_not_found: '电脑上找不到这份行程或备份回执',
    mobile_inbox_disabled: '电脑收件箱尚未启用',
    mobile_inbox_invalid: '电脑未能验证本次资料，请保留原草稿并检查后重试',
    mobile_inbox_too_large: '资料超过电脑允许的大小或图片限制，原草稿仍保留',
    mobile_inbox_conflict: '电脑已有这份草稿的不同提交，原草稿仍保留',
    mobile_inbox_context_stale: '酒店流程已变化；电脑确认尚未接收，可重新选择当前目标',
    mobile_inbox_not_found: '电脑尚未保存这份资料的接收回执',
    mobile_inbox_status_unavailable: '电脑暂时无法确认资料处理状态'
  }

  return new MobileApiError(knownMessages[code || ''] || `电脑连接请求失败（HTTP ${status}）`, status, code)
}

function assertResponseOrigin(requestOrigin: string, responseUrl?: string): void {
  if (!responseUrl) return
  try {
    if (new URL(responseUrl).origin !== requestOrigin) {
      throw new MobileApiError('电脑响应的来源地址发生变化，已阻止连接', undefined, 'mobile_response_origin_mismatch')
    }
  } catch (error) {
    if (error instanceof MobileApiError) throw error
    throw new MobileApiError('电脑响应地址无效，已阻止连接', undefined, 'mobile_response_origin_mismatch')
  }
}

async function requestBrowser<T>(
  url: string,
  origin: string,
  request: MobileRequest
): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (request.body) headers['Content-Type'] = 'application/json'
  if (request.bearerToken) headers.Authorization = `Bearer ${request.bearerToken}`
  const controller = new AbortController()
  const timeout = window.setTimeout(() => controller.abort(), request.timeoutMs ?? MOBILE_HTTP_DEFAULT_TIMEOUT_MS)
  const target = new URL(url)
  if (request.params) {
    target.searchParams.set('offset', String(request.params.offset))
    target.searchParams.set('limit', String(request.params.limit))
  }

  try {
    const response = await fetch(target.toString(), {
      method: request.method,
      headers,
      ...(request.body && { body: JSON.stringify(request.body) }),
      mode: 'cors',
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'error',
      signal: controller.signal
    })
    assertResponseOrigin(origin, response.url)
    const payload = parsePayload(await response.text())
    if (!response.ok) throw errorFromResponse(response.status, payload)
    return payload as T
  } catch (error) {
    if (error instanceof MobileApiError) throw error
    // Do not expose request internals; in particular never echo the submitted password.
    throw new MobileApiError('无法连接电脑。请检查地址、网络和电脑端服务；重定向响应已被阻止。')
  } finally {
    window.clearTimeout(timeout)
  }
}

async function requestNative<T>(
  origin: string,
  endpoint: MobileEndpoint,
  request: MobileRequest
): Promise<T> {
  let response: HttpResponse
  try {
    response = await mobilePlatform.request(buildNativeHttpOptions(origin, endpoint, request))
  } catch {
    throw new MobileApiError('无法连接电脑。请检查地址、网络和电脑端服务。')
  }
  assertResponseOrigin(origin, response.url)
  const payload = parsePayload(response.data)
  if (response.status < 200 || response.status >= 300) {
    throw errorFromResponse(response.status, payload)
  }
  return payload as T
}

export async function requestMobileApi<T>(
  rawOrigin: string,
  endpoint: MobileEndpoint,
  request: MobileRequest
): Promise<T> {
  const origin = normalizeMobileServerOrigin(rawOrigin)
  const url = `${origin}${endpoint}`
  if (mobilePlatform.isNative()) return requestNative<T>(origin, endpoint, request)
  return requestBrowser<T>(url, origin, request)
}
