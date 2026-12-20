import { MobileApiError } from './http'
import { withConnectedNotebookBackup } from './connection'
import { createNotebookStore, NotebookStoreError } from './notebook-store'
import type { NotebookStore, NotebookStoreReadState } from './notebook-store'
import {
  assertReceipt,
  normalizeNotebookUuid,
  NotebookValidationError,
  MAX_NOTEBOOK_ENTRIES,
  MAX_NOTEBOOK_LABEL_CHARACTERS,
  MAX_NOTEBOOK_TARGET_ID_CHARACTERS,
  MAX_NOTEBOOK_TEXT_CHARACTERS
} from './notebook-validation'
import type {
  Notebook,
  NotebookAnchor,
  NotebookEntry,
  NotebookReadResult,
  NotebookServiceApi,
  SaveNotebookEntryInput
} from './notebook-types'
import type { SnapshotPayload } from './snapshot-types'

export async function readNotebook(snapshot: SnapshotPayload): Promise<NotebookReadResult> {
  try { return toPublicResult(await createNotebookStore().read(snapshot)) }
  catch (error) { return unavailableResult(error) }
}

export async function saveEntry(snapshot: SnapshotPayload, input: SaveNotebookEntryInput): Promise<NotebookReadResult> {
  const store = createNotebookStore()
  try {
    validateSaveInput(input)
    const state = await store.mutate(snapshot, input.expected_notebook_revision, current => {
      validateNewAnchor(snapshot, input.kind, input.anchor, current, input.id)
      const now = nextTimestamp(current?.updated_at)
      if (!current) {
        if (input.expected_notebook_revision !== 0) throw conflictError('本机没有这份笔记本修订，请重新读取后再试。')
        const notebookId = createUuid()
        const entry = createEntry(snapshot, input, now)
        return {
          schema_version: 1,
          notebook_id: notebookId,
          server_id: normalizeNotebookUuid(snapshot.server_id)!,
          trip_id: normalizeNotebookUuid(snapshot.trip_id)!,
          revision: 1,
          updated_at: now,
          entries: [entry]
        }
      }

      if (input.id) {
        const index = current.entries.findIndex(entry => entry.id === input.id)
        if (index < 0) throw conflictError('这条个人记录已变化，请重新读取后再编辑。')
        const existing = current.entries[index]!
        if (existing.deleted) throw conflictError('已删除的个人记录不能直接编辑；请新建一条记录。')
        if (input.expected_entry_revision !== undefined && input.expected_entry_revision !== existing.revision) {
          throw conflictError('这条个人记录已被更新，请重新读取后再编辑。')
        }
        if (existing.kind !== input.kind || !sameAnchor(existing.anchor, input.anchor)) {
          throw conflictError('编辑记录不能更换类型或行程锚点。')
        }
        const completed = input.kind === 'note' ? false : (input.completed ?? existing.completed)
        if (existing.text === input.text && existing.completed === completed) return current
        const entry: NotebookEntry = {
          ...existing,
          text: input.text,
          completed,
          revision: existing.revision + 1,
          updated_at: now
        }
        const entries = [...current.entries]
        entries[index] = entry
        return { ...current, revision: current.revision + 1, updated_at: now, entries }
      }

      if (input.expected_entry_revision !== undefined) throw conflictError('新增记录不能带已有条目修订号。')
      if (current.entries.some(entry => entry.id === input.id)) throw conflictError('个人记录ID已存在。')
      if (current.entries.length >= MAX_NOTEBOOK_ENTRIES) throw invalidEntryError('单个笔记本最多保存500条个人记录。')
      const entry = createEntry(snapshot, input, now)
      return { ...current, revision: current.revision + 1, updated_at: now, entries: [...current.entries, entry] }
    })
    return toPublicResult(state)
  } catch (error) {
    return stateWithWarning(snapshot, store, error)
  }
}

export async function setEntryCompleted(
  snapshot: SnapshotPayload,
  id: string,
  completed: boolean,
  expected_revision: number
): Promise<NotebookReadResult> {
  const store = createNotebookStore()
  try {
    if (typeof completed !== 'boolean' || !normalizeNotebookUuid(id) || !Number.isSafeInteger(expected_revision) || expected_revision < 1) {
      throw invalidEntryError('待办状态或修订信息无效。')
    }
    const state = await store.mutate(snapshot, null, current => {
      if (!current) throw new NotebookStoreError('notebook_missing', '尚无本机个人记录。')
      const index = current.entries.findIndex(entry => entry.id === id.toLowerCase())
      if (index < 0) throw new NotebookStoreError('notebook_missing', '找不到这条个人记录。')
      const existing = current.entries[index]!
      if (existing.kind !== 'todo' || existing.deleted) throw conflictError('这条待办已变化，请重新读取后再试。')
      if (existing.revision !== expected_revision) throw conflictError('这条待办已被更新，请重新读取后再试。')
      if (existing.completed === completed) return current
      const now = nextTimestamp(current.updated_at)
      const entries = [...current.entries]
      entries[index] = { ...existing, completed, revision: existing.revision + 1, updated_at: now }
      return { ...current, revision: current.revision + 1, updated_at: now, entries }
    })
    return toPublicResult(state)
  } catch (error) {
    return stateWithWarning(snapshot, store, error)
  }
}

export async function deleteEntry(snapshot: SnapshotPayload, id: string, expected_revision: number): Promise<NotebookReadResult> {
  const store = createNotebookStore()
  try {
    if (!normalizeNotebookUuid(id) || !Number.isSafeInteger(expected_revision) || expected_revision < 1) {
      throw invalidEntryError('个人记录ID或修订信息无效。')
    }
    const state = await store.mutate(snapshot, null, current => {
      if (!current) throw new NotebookStoreError('notebook_missing', '尚无本机个人记录。')
      const index = current.entries.findIndex(entry => entry.id === id.toLowerCase())
      if (index < 0) throw new NotebookStoreError('notebook_missing', '找不到这条个人记录。')
      const existing = current.entries[index]!
      if (existing.revision !== expected_revision) throw conflictError('这条个人记录已被更新，请重新读取后再试。')
      if (existing.deleted) return current
      const now = nextTimestamp(current.updated_at)
      const entries = [...current.entries]
      entries[index] = { ...existing, deleted: true, revision: existing.revision + 1, updated_at: now }
      return { ...current, revision: current.revision + 1, updated_at: now, entries }
    })
    return toPublicResult(state)
  } catch (error) {
    return stateWithWarning(snapshot, store, error)
  }
}

export async function backupNotebook(snapshot: SnapshotPayload): Promise<NotebookReadResult> {
  const store = createNotebookStore()
  let initial: NotebookStoreReadState
  try { initial = await store.read(snapshot) }
  catch (error) { return unavailableResult(error) }
  if (initial.read_only) return toPublicResult(initial)
  if (!initial.notebook || !initial.record) {
    return { ...toPublicResult(initial), warning: '还没有本机个人记录可备份。' }
  }
  if (initial.is_current_revision_backed_up) return toPublicResult(initial)

  const notebook = initial.notebook
  const record = initial.record
  const expected = {
    server_id: notebook.server_id,
    trip_id: notebook.trip_id,
    notebook_id: notebook.notebook_id,
    revision: notebook.revision,
    payload_sha256: record.wire.payload_sha256
  }

  try {
    const saved = await withConnectedNotebookBackup(async connection => {
      if (connection.server_id !== notebook.server_id) {
        throw new MobileApiError('当前连接的电脑与这份本机记录来源不同；记录仍保留在手机上。', undefined, 'mobile_server_mismatch')
      }
      let rawReceipt: unknown
      try {
        rawReceipt = await connection.postRevision<unknown>(notebook.trip_id, notebook.notebook_id, notebook.revision, record.wire)
      } catch (postError) {
        if (!connection.isSessionCurrent() || !isAmbiguousBackupError(postError)) throw postError
        try {
          rawReceipt = await connection.getReceipt<unknown>(notebook.trip_id, notebook.notebook_id, notebook.revision)
        } catch {
          // A timed-out upload may still have committed. Leave local data and receipts untouched;
          // the next explicit retry uses the same immutable revision and idempotency key.
          throw postError
        }
      }
      const receipt = assertReceipt(rawReceipt, expected)
      const persisted = await store.saveReceipt(snapshot, receipt)
      if (!connection.isSessionCurrent()) {
        throw new MobileApiError('电脑连接已变化；回执只属于原电脑来源，不能表示当前连接已备份。', undefined, 'mobile_notebook_receipt_session_changed')
      }
      return persisted
    })
    return toPublicResult(saved)
  } catch (error) {
    return stateWithWarning(snapshot, store, error, backupWarning(error))
  }
}

export const notebookService: NotebookServiceApi = {
  readNotebook,
  saveEntry,
  setEntryCompleted,
  deleteEntry,
  backupNotebook
}

function createEntry(snapshot: SnapshotPayload, input: SaveNotebookEntryInput, timestamp: string): NotebookEntry {
  const id = input.id ? normalizeNotebookUuid(input.id) : createUuid()
  if (!id) throw invalidEntryError('个人记录ID无效。')
  return {
    id,
    kind: input.kind,
    text: input.text,
    completed: input.kind === 'note' ? false : (input.completed ?? false),
    deleted: false,
    revision: 1,
    created_at: timestamp,
    updated_at: timestamp,
    source_trip_version_id: normalizeNotebookUuid(snapshot.trip_version_id)!,
    source_plan_hash: snapshot.plan_hash,
    anchor: normalizeAnchor(input.anchor)
  }
}

function validateSaveInput(input: SaveNotebookEntryInput): void {
  if (!input || (input.kind !== 'note' && input.kind !== 'todo')) throw invalidEntryError('请选择备注或待办类型。')
  if (typeof input.text !== 'string' || [...input.text].length > MAX_NOTEBOOK_TEXT_CHARACTERS) throw invalidEntryError('个人记录文字不能超过4000字符。')
  if (!Number.isSafeInteger(input.expected_notebook_revision) || input.expected_notebook_revision < 0) throw invalidEntryError('笔记本修订信息无效。')
  if (input.expected_entry_revision !== undefined && (!Number.isSafeInteger(input.expected_entry_revision) || input.expected_entry_revision < 1)) {
    throw invalidEntryError('个人记录修订信息无效。')
  }
  if (input.id !== undefined && !normalizeNotebookUuid(input.id)) throw invalidEntryError('个人记录ID无效。')
  if (input.completed !== undefined && typeof input.completed !== 'boolean') throw invalidEntryError('待办状态无效。')
  if (input.kind === 'note' && input.completed === true) throw invalidEntryError('备注不能设置待办完成状态。')
  normalizeAnchor(input.anchor)
}

function validateNewAnchor(snapshot: SnapshotPayload, kind: 'note' | 'todo', anchor: NotebookAnchor, current: Notebook | null, id: string | undefined): void {
  if (id && current?.entries.some(entry => entry.id === id.toLowerCase())) return
  const normalized = normalizeAnchor(anchor)
  if (normalized.kind === 'trip') {
    if (normalized.target_id !== normalizeNotebookUuid(snapshot.trip_id)) throw invalidEntryError('行程级个人记录目标与当前行程不匹配。')
    return
  }
  if (kind !== 'todo') throw invalidEntryError('准备事项锚点只能用于待办。')
  const matchCount = snapshot.readiness.items.filter(item => item.id === normalized.target_id).length
  if (matchCount !== 1) throw invalidEntryError('准备事项已变化或无法唯一确认，个人待办未保存。')
}

function normalizeAnchor(input: NotebookAnchor): NotebookAnchor {
  if (!input || (input.kind !== 'trip' && input.kind !== 'readiness') || typeof input.target_id !== 'string' || typeof input.label !== 'string') {
    throw invalidEntryError('个人记录锚点格式无效。')
  }
  if (!input.target_id || [...input.target_id].length > MAX_NOTEBOOK_TARGET_ID_CHARACTERS || [...input.label].length > MAX_NOTEBOOK_LABEL_CHARACTERS) {
    throw invalidEntryError('个人记录锚点长度无效。')
  }
  return { kind: input.kind, target_id: input.target_id, label: input.label }
}

function sameAnchor(left: NotebookAnchor, right: NotebookAnchor): boolean {
  return left.kind === right.kind && left.target_id === right.target_id && left.label === right.label
}

function nextTimestamp(previous: string | undefined): string {
  const now = Date.now()
  const previousMs = previous ? Date.parse(previous) : Number.NEGATIVE_INFINITY
  const nextMs = Math.max(now, Number.isFinite(previousMs) ? previousMs + 1 : now)
  return new Date(nextMs).toISOString()
}

function createUuid(): string {
  const cryptoApi = globalThis.crypto
  if (!cryptoApi) throw invalidEntryError('设备无法安全生成个人记录ID。')
  if (typeof cryptoApi.randomUUID === 'function') return cryptoApi.randomUUID().toLowerCase()
  const bytes = cryptoApi.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6]! & 0x0f) | 0x40
  bytes[8] = (bytes[8]! & 0x3f) | 0x80
  const hex = [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

function toPublicResult(state: NotebookStoreReadState): NotebookReadResult {
  return {
    notebook: state.notebook,
    receipt: state.receipt,
    read_only: state.read_only,
    warning: state.warning,
    is_current_revision_backed_up: state.is_current_revision_backed_up
  }
}

async function stateWithWarning(
  snapshot: SnapshotPayload,
  store: NotebookStore,
  error: unknown,
  warningOverride?: string | null
): Promise<NotebookReadResult> {
  let state: NotebookReadResult
  try { state = toPublicResult(await store.read(snapshot)) }
  catch { state = unavailableResult(error) }
  return { ...state, warning: warningOverride || serviceWarning(error) || state.warning }
}

function unavailableResult(error: unknown): NotebookReadResult {
  return {
    notebook: null,
    receipt: null,
    read_only: true,
    warning: serviceWarning(error) || '本机个人记录无法访问；没有删除或替换旧修订。',
    is_current_revision_backed_up: false
  }
}

function serviceWarning(error: unknown): string | null {
  if (error instanceof NotebookStoreError) {
    switch (error.code) {
      case 'storage_unavailable': return '本机个人记录存储暂不可用；已有修订保持不变。'
      case 'storage_write_failed': return '本机未能保存个人记录；已有修订保持不变。'
      case 'storage_readback_failed': return '本机读回确认失败；请重新读取后确认保存状态。'
      case 'notebook_conflict': return '个人记录已变化或发生冲突，请重新读取后再试。'
      case 'notebook_read_only': return '个人记录存在无法安全处理的修订，当前已暂停编辑。'
      case 'notebook_missing': return '找不到这条个人记录；其他记录保持不变。'
      case 'receipt_conflict': return '电脑回执无法与本机修订对应；本机记录仍保留。'
      case 'invalid_notebook': return '个人记录内容无效，未替换已有修订。'
    }
  }
  if (error instanceof NotebookValidationError) return error.message
  if (error instanceof MobileApiError) return error.message
  if (error instanceof Error) return error.message
  return null
}

function backupWarning(error: unknown): string | null {
  if (error instanceof MobileApiError && error.code === 'mobile_notebook_receipt_session_changed') {
    return '电脑连接已变化；回执只属于原电脑来源，不能表示当前连接已备份。'
  }
  if (error instanceof MobileApiError && error.code === 'mobile_operation_superseded') {
    return '电脑连接已变化，本次回执未应用；本机个人记录仍保留。'
  }
  if (error instanceof MobileApiError && (error.status === undefined || error.status >= 500) && error.code !== 'mobile_reauth_required') {
    return '电脑是否已收到本次备份暂不能确认；本机记录未删除，可重试同一修订。'
  }
  if (error instanceof NotebookStoreError && error.code === 'storage_readback_failed') {
    return '电脑已返回回执，但本机确认未能保存；本机记录仍保留，可重试同一修订。'
  }
  return serviceWarning(error) || '电脑备份未确认；本机个人记录仍保留。'
}

function isAmbiguousBackupError(error: unknown): boolean {
  return error instanceof MobileApiError && (error.status === undefined || error.status >= 500)
}

function conflictError(message: string): NotebookStoreError {
  return new NotebookStoreError('notebook_conflict', message)
}

function invalidEntryError(message: string): NotebookStoreError {
  return new NotebookStoreError('invalid_notebook', message)
}
