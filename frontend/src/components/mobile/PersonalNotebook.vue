<template>
  <section ref="notebookCard" class="notebook-card" aria-labelledby="personal-notebook-title" data-testid="personal-notebook">
    <header class="notebook-heading">
      <div>
        <p class="eyebrow">只保存在本机，按需备份</p>
        <h2 id="personal-notebook-title">我的记录</h2>
      </div>
      <span v-if="notebook" class="revision-pill" data-testid="notebook-revision">本机修订 {{ notebook.revision }}</span>
    </header>

    <p class="notebook-intro">
      备注和待办是你的个人记录，不会修改电脑上的行程、准备进度或票务状态。
    </p>

    <p v-if="loading" class="notebook-loading" aria-live="polite">正在读取本机个人记录…</p>
    <p v-else-if="readError" class="notebook-error" role="alert" data-testid="notebook-read-error">
      {{ readError }} 现有离线行程仍可查看。
    </p>

    <template v-else>
      <p v-if="sourceMismatch" class="notebook-error" role="alert" data-testid="notebook-source-mismatch">
        行程来源正在切换；未保存输入仍保留，个人记录写入已暂停。
        <button v-if="draftKind" class="text-action" type="button" :disabled="savingEntryId !== null" @click="cancelDraft">取消未保存输入并读取新来源</button>
      </p>

      <template v-if="!sourceMismatch">
        <p v-if="readOnly" class="notebook-warning" role="status" data-testid="notebook-read-only">
          {{ readOnlyMessage }}
        </p>
        <p v-else-if="readResult?.warning" class="notebook-warning" role="status" data-testid="notebook-warning">
          有本机记录需要注意；为保护已有内容，写入可能暂不可用。
        </p>

        <div class="notebook-status" data-testid="notebook-local-status">
          <span class="status-dot" :class="{ saved: notebook && !readOnly }" aria-hidden="true"></span>
          <span v-if="notebook">本机记录已读回修订 {{ notebook.revision }}</span>
          <span v-else>还没有本机个人记录；保存第一条时会创建独立笔记本。</span>
        </div>

      <section class="notebook-subsection" aria-labelledby="trip-entries-title">
        <div class="subsection-heading">
          <div>
            <h3 id="trip-entries-title">行程备注与自建待办</h3>
            <p>与整个行程关联；新版本仍会保留，并标明记录时的上下文。</p>
          </div>
        </div>

        <div v-if="tripEntries.length" class="entry-list" data-testid="trip-notebook-entries">
          <article v-for="entry in tripEntries" :key="entry.id" class="notebook-entry" :data-testid="`notebook-entry-${entry.kind}`">
            <label v-if="entry.kind === 'todo'" class="entry-check">
              <input
                type="checkbox"
                :checked="entry.completed"
                :disabled="!canWrite || savingEntryId === entry.id"
                :aria-label="`${entry.completed ? '恢复' : '完成'}待办：${entry.text}`"
                @change="toggleEntry(entry, $event)"
              />
              <span class="sr-only">{{ entry.completed ? '已完成' : '未完成' }}</span>
            </label>
            <span v-else class="entry-note-mark" aria-hidden="true">记</span>
            <div class="entry-copy">
              <span class="entry-kind">{{ entry.kind === 'note' ? '行程备注' : entry.completed ? '个人待办 · 已完成' : '个人待办' }}</span>
              <p>{{ entry.text }}</p>
              <small>{{ sourceContextLabel(entry) }} · 更新于 {{ formatDateTime(entry.updated_at) }}</small>
            </div>
            <div class="entry-actions">
              <button type="button" class="text-action" :disabled="!canWrite || savingEntryId === entry.id" @click="editEntry(entry)">编辑</button>
              <button type="button" class="text-action danger" :disabled="!canWrite || savingEntryId === entry.id" @click="removeEntry(entry)">删除</button>
            </div>
          </article>
        </div>
        <p v-else class="notebook-empty">还没有行程备注或自建待办。</p>

        <div class="new-entry-actions">
          <button type="button" class="notebook-button secondary" :disabled="!canWrite || savingEntryId !== null" @click="startNewEntry('note')">新增备注</button>
          <button type="button" class="notebook-button secondary" :disabled="!canWrite || savingEntryId !== null" @click="startNewEntry('todo')">新增待办</button>
        </div>
      </section>
      </template>

      <form v-if="draftKind" class="notebook-editor" data-testid="notebook-editor" @submit.prevent="saveDraft">
        <div class="editor-title-row">
          <h3>{{ editingEntry ? (draftKind === 'note' ? '编辑行程备注' : '编辑个人待办') : (draftKind === 'note' ? '新增行程备注' : '新增个人待办') }}</h3>
          <span>{{ draftText.length }} / 4000</span>
        </div>
        <p v-if="hasUnsavedDraft" class="draft-unsaved" data-testid="notebook-unsaved">尚未保存；离开或切换行程前请先保存或取消。</p>
        <label class="form-label" for="personal-notebook-text">内容</label>
        <textarea
          id="personal-notebook-text"
          v-model="draftText"
          data-testid="notebook-text"
          maxlength="4000"
          rows="4"
          :disabled="savingEntryId !== null || sourceMismatch"
          placeholder="写下给自己的提醒或想法"
        ></textarea>
        <label v-if="draftKind === 'todo' && !editingEntry" class="form-label" for="personal-notebook-anchor">
          关联位置
        </label>
        <select
          v-if="draftKind === 'todo' && !editingEntry"
          id="personal-notebook-anchor"
          v-model="selectedReadinessId"
          data-testid="notebook-anchor"
          :disabled="savingEntryId !== null || sourceMismatch"
        >
          <option value="">整个行程</option>
          <option v-for="item in availableReadinessItems" :key="item.id" :value="item.id">
            准备事项：{{ item.title }}
          </option>
        </select>
        <p v-if="editingEntry && editingEntry.anchor.kind === 'readiness'" class="anchor-context">
          保留原准备事项关联：{{ editingEntry.anchor.label }}
        </p>
        <p v-else-if="draftKind === 'note'" class="anchor-context">行程备注始终关联整个行程。</p>
        <div class="editor-actions">
          <button class="notebook-button primary" type="submit" :disabled="!canWrite || savingEntryId !== null || !draftText.trim()">
            {{ savingEntryId ? '正在保存…' : '保存记录' }}
          </button>
          <button class="notebook-button secondary" type="button" :disabled="savingEntryId !== null" @click="cancelDraft">取消输入</button>
        </div>
      </form>

      <template v-if="!sourceMismatch">
      <section class="notebook-subsection readiness-notes" aria-labelledby="personal-readiness-title" data-testid="personal-readiness-marks">
        <div class="subsection-heading">
          <div>
            <h3 id="personal-readiness-title">准备事项的个人标记</h3>
            <p>勾选只代表你在手机上的个人处理标记，不会改变电脑端状态。</p>
          </div>
        </div>
        <div v-if="currentReadinessItems.length" class="readiness-note-list">
          <article v-for="item in currentReadinessItems" :key="item.id" class="readiness-note-item">
            <div class="readiness-note-heading">
              <div>
                <strong>{{ item.title }}</strong>
                <small>电脑下载状态：{{ progressLabel(item.progress) }}</small>
              </div>
              <label class="personal-check-label">
                <input
                  type="checkbox"
                  :checked="isReadinessPersonallyComplete(item)"
                  :disabled="!canWrite || activeMarkerId === item.id || savingEntryId !== null"
                  :aria-label="`本机个人标记：${item.title}`"
                  data-testid="readiness-personal-checkbox"
                  @change="toggleReadinessMark(item, $event)"
                />
                <span>我已自行处理</span>
              </label>
            </div>
            <div v-if="readinessEntries(item).length" class="readiness-entry-list">
              <article v-for="entry in readinessEntries(item)" :key="entry.id" class="readiness-entry">
                <span class="entry-kind">{{ entry.kind === 'note' ? '备注' : entry.completed ? '个人待办 · 已完成' : '个人待办' }}</span>
                <p>{{ entry.text }}</p>
                <div class="entry-actions">
                  <button type="button" class="text-action" :disabled="!canWrite || savingEntryId === entry.id" @click="editEntry(entry)">编辑</button>
                  <button type="button" class="text-action danger" :disabled="!canWrite || savingEntryId === entry.id" @click="removeEntry(entry)">删除</button>
                </div>
              </article>
            </div>
          </article>
        </div>
        <p v-else class="notebook-empty">当前快照没有对应的准备事项；旧版标记仍保留在下方。</p>
      </section>

      <section v-if="oldReadinessEntries.length" class="notebook-subsection old-entry-section" aria-labelledby="old-notebook-title" data-testid="old-version-notes">
        <div class="subsection-heading">
          <div>
            <h3 id="old-notebook-title">旧版准备事项记录</h3>
            <p>这些记录保留在原版本上下文中，没有按名称、位置或数组顺序迁移到当前版本。</p>
          </div>
        </div>
        <article v-for="entry in oldReadinessEntries" :key="entry.id" class="notebook-entry old-entry">
          <label v-if="entry.kind === 'todo'" class="entry-check">
            <input
              type="checkbox"
              :checked="entry.completed"
              :disabled="!canWrite || savingEntryId === entry.id"
              :aria-label="`${entry.completed ? '恢复' : '完成'}旧版个人待办：${entry.text}`"
              @change="toggleEntry(entry, $event)"
            />
          </label>
          <span v-else class="entry-note-mark" aria-hidden="true">记</span>
          <div class="entry-copy">
            <span class="entry-kind">{{ entry.anchor.label }} · {{ entry.kind === 'note' ? '备注' : entry.completed ? '个人待办 · 已完成' : '个人待办' }}</span>
            <p>{{ entry.text }}</p>
            <small>关联旧版本；不会自动附着到当前同名事项。</small>
          </div>
          <div class="entry-actions">
            <button type="button" class="text-action" :disabled="!canWrite || savingEntryId === entry.id" @click="editEntry(entry)">编辑</button>
            <button type="button" class="text-action danger" :disabled="!canWrite || savingEntryId === entry.id" @click="removeEntry(entry)">删除</button>
          </div>
        </article>
      </section>

      <section class="backup-panel" aria-labelledby="notebook-backup-title" data-testid="notebook-backup">
        <div class="backup-copy">
          <p class="eyebrow">电脑端个人记录副本</p>
          <h3 id="notebook-backup-title">备份回执</h3>
          <p>{{ backupStatusLabel }}</p>
          <small v-if="receipt">最近回执：{{ formatDateTime(receipt.received_at) }}</small>
        </div>
        <button
          type="button"
          class="notebook-button secondary backup-button"
          :disabled="!canWrite || !notebook || !connectionActive || backupPending"
          data-testid="backup-notebook"
          @click="backup"
        >
          {{ backupPending ? `正在备份修订 ${backupPendingRevision}…` : '备份到电脑' }}
        </button>
      </section>
      <p v-if="!connectionActive && notebook" class="backup-offline-note">本机记录可离线继续编辑；连接电脑后可显式备份并取得持久回执。</p>
      </template>
    </template>

    <p v-if="statusMessage" class="notebook-status-message" :class="statusKind" role="status" aria-live="polite" data-testid="notebook-status">
      {{ statusMessage }}
    </p>
  </section>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate } from 'vue-router'
import { hasActiveMobileSession } from '@/mobile/connection'
import type { SnapshotPayload, SnapshotReadinessItem } from '@/mobile/snapshot-types'
import type { NotebookEntry, NotebookReadResult, NotebookServiceApi, SaveNotebookEntryInput } from '@/mobile/notebook-types'

const props = defineProps<{
  snapshot: SnapshotPayload
  service: NotebookServiceApi
}>()

const notebookCard = ref<HTMLElement | null>(null)
const loading = ref(true)
const readError = ref('')
const sourceMismatch = ref(false)
const loadedSourceKey = ref('')
const readResult = ref<NotebookReadResult | null>(null)
const statusMessage = ref('')
const statusKind = ref<'success' | 'warning' | 'error' | 'info'>('info')
const connectionActive = ref(hasActiveMobileSession())
const draftKind = ref<'note' | 'todo' | null>(null)
const draftText = ref('')
const selectedReadinessId = ref('')
const editingEntry = ref<NotebookEntry | null>(null)
const savingEntryId = ref<string | null>(null)
const localWritePending = ref(false)
const activeMarkerId = ref<string | null>(null)
const backupPending = ref(false)
const backupPendingRevision = ref<number | null>(null)

const notebook = computed(() => readResult.value?.notebook ?? null)
const receipt = computed(() => readResult.value?.receipt ?? null)
const readOnly = computed(() => readResult.value?.read_only ?? false)
const canWrite = computed(() => !loading.value && !readError.value && !sourceMismatch.value && !readOnly.value && !localWritePending.value)
const readOnlyMessage = computed(() => readResult.value?.warning
  ? '个人记录修订存在无法确认的情况；当前只读，旧修订没有被覆盖。'
  : '当前个人记录为只读状态；可以查看，但不能新增、编辑、勾选或删除。')
const currentReadinessItems = computed(() => props.snapshot.readiness.items)
const activeEntries = computed(() => (notebook.value?.entries ?? []).filter(entry => !entry.deleted))
const tripEntries = computed(() => activeEntries.value.filter(entry => entry.anchor.kind === 'trip'))
const oldReadinessEntries = computed(() => activeEntries.value.filter(entry =>
  entry.anchor.kind === 'readiness' && !isCurrentReadinessEntry(entry)
))
const availableReadinessItems = computed(() => currentReadinessItems.value.filter(item => !readinessTodoEntry(item)))
const backupStatusLabel = computed(() => {
  if (!notebook.value) return '保存个人记录后，可将固定修订备份到电脑。'
  if (readResult.value?.warning && receipt.value) {
    return `已读到修订 ${receipt.value.revision} 的回执，但来源或确认状态有警告；当前连接备份状态需重新核对。`
  }
  if (readResult.value?.warning) return '来源或本机回执状态有警告；当前连接备份状态未确认。'
  if (readResult.value?.is_current_revision_backed_up) return `当前本机修订 ${notebook.value.revision} 已由电脑保存。`
  if (receipt.value && receipt.value.revision < notebook.value.revision) {
    return `电脑已保存修订 ${receipt.value.revision}；本机当前修订 ${notebook.value.revision} 尚未备份。`
  }
  return '本机记录与电脑备份分开保存；当前修订尚未取得电脑持久回执。'
})
const hasUnsavedDraft = computed(() => {
  if (!draftKind.value) return false
  if (!editingEntry.value) return draftText.value.length > 0 || selectedReadinessId.value.length > 0
  return draftText.value !== editingEntry.value.text
})

let readSequence = 0

watch(
  () => sourceKey(props.snapshot),
  async (key, _previous, onCleanup) => {
    const sequence = ++readSequence
    let isCurrentRead = true
    onCleanup(() => { isCurrentRead = false })
    if (loadedSourceKey.value && loadedSourceKey.value !== key && hasUnsavedDraft.value) {
      sourceMismatch.value = true
      statusMessage.value = '未保存输入仍保留；来源已变化，因此不会将这段输入写入其他行程。请先保存或取消。'
      statusKind.value = 'warning'
      return
    }
    sourceMismatch.value = false
    await readNotebookForSource(key, sequence, () => isCurrentRead)
  },
  { immediate: true }
)

onBeforeRouteLeave(() => guardSourceChange())
onBeforeRouteUpdate((to, from) => {
  const sourceChanged = to.params.serverId !== from.params.serverId || to.params.tripId !== from.params.tripId
  return sourceChanged ? guardSourceChange() : true
})

function guardSourceChange(): boolean {
  if (!hasUnsavedDraft.value) return true
  statusMessage.value = '有尚未保存的输入；请先保存或取消，再离开当前行程。'
  statusKind.value = 'warning'
  void nextTick(() => {
    const notice = notebookCard.value?.querySelector<HTMLElement>('[data-testid="notebook-status"]')
    const target = notice ?? notebookCard.value
    target?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  })
  return false
}

async function readNotebookForSource(key: string, sequence: number, isCurrent: () => boolean): Promise<void> {
  loading.value = true
  readError.value = ''
  statusMessage.value = ''
  const snapshot = props.snapshot
  try {
    const result = await props.service.readNotebook(snapshot)
    if (!isCurrent() || sequence !== readSequence || sourceKey(props.snapshot) !== key) return
    readResult.value = result
    loadedSourceKey.value = key
    connectionActive.value = hasActiveMobileSession()
    if (result.warning) {
      statusMessage.value = '部分个人记录无法确认；为保护已有修订，写入可能暂不可用。'
      statusKind.value = 'warning'
    }
  } catch {
    if (isCurrent() && sequence === readSequence) {
      readError.value = '本机个人记录暂时无法读取；没有自动创建空笔记本，也没有修改已保存记录。'
    }
  } finally {
    if (isCurrent() && sequence === readSequence) loading.value = false
  }
}

function sourceKey(snapshot: SnapshotPayload): string {
  return `${snapshot.server_id}/${snapshot.trip_id}/${snapshot.trip_version_id}/${snapshot.plan_hash}`
}

function isCurrentReadinessEntry(entry: NotebookEntry): boolean {
  return entry.anchor.kind === 'readiness' &&
    entry.source_trip_version_id === props.snapshot.trip_version_id &&
    entry.source_plan_hash === props.snapshot.plan_hash &&
    currentReadinessItems.value.some(item => item.id === entry.anchor.target_id)
}

function readinessEntries(item: SnapshotReadinessItem): NotebookEntry[] {
  const entry = activeEntries.value.find(candidate =>
    isCurrentReadinessEntry(candidate) &&
    candidate.anchor.kind === 'readiness' &&
    candidate.anchor.target_id === item.id
  )
  return entry ? [entry] : []
}

function readinessTodoEntry(item: SnapshotReadinessItem): NotebookEntry | null {
  return activeEntries.value.find(entry =>
    entry.kind === 'todo' &&
    isCurrentReadinessEntry(entry) &&
    entry.anchor.kind === 'readiness' &&
    entry.anchor.target_id === item.id
  ) ?? null
}

function isReadinessPersonallyComplete(item: SnapshotReadinessItem): boolean {
  return readinessTodoEntry(item)?.completed ?? false
}

function startNewEntry(kind: 'note' | 'todo'): void {
  if (!canWrite.value) return
  if (hasUnsavedDraft.value) {
    statusMessage.value = '已有输入尚未保存；请先保存或取消，再开始另一条记录。'
    statusKind.value = 'warning'
    return
  }
  editingEntry.value = null
  draftKind.value = kind
  draftText.value = ''
  selectedReadinessId.value = ''
  statusMessage.value = ''
}

function editEntry(entry: NotebookEntry): void {
  if (!canWrite.value) return
  if (hasUnsavedDraft.value) {
    statusMessage.value = '已有输入尚未保存；请先保存或取消，再编辑其他记录。'
    statusKind.value = 'warning'
    return
  }
  editingEntry.value = entry
  draftKind.value = entry.kind
  draftText.value = entry.text
  selectedReadinessId.value = entry.anchor.kind === 'readiness' ? entry.anchor.target_id : ''
  statusMessage.value = ''
}

async function cancelDraft(): Promise<void> {
  const reloadChangedSource = sourceMismatch.value
  editingEntry.value = null
  draftKind.value = null
  draftText.value = ''
  selectedReadinessId.value = ''
  if (reloadChangedSource) {
    sourceMismatch.value = false
    loadedSourceKey.value = ''
    const key = sourceKey(props.snapshot)
    const sequence = ++readSequence
    await readNotebookForSource(key, sequence, () => sourceKey(props.snapshot) === key)
    statusMessage.value = readError.value
      ? '未保存输入已取消，但当前行程的本机记录读取失败；没有写入其他来源。'
      : '未保存输入已取消，已重新读取当前行程的本机记录。'
    statusKind.value = readError.value ? 'warning' : 'info'
  } else {
    statusMessage.value = '未保存输入已取消；已保存的个人记录不受影响。'
    statusKind.value = 'info'
  }
}

function draftAnchor(snapshot: SnapshotPayload, kind: 'note' | 'todo'): NotebookEntry['anchor'] {
  if (editingEntry.value) return editingEntry.value.anchor
  if (kind === 'todo' && selectedReadinessId.value) {
    const item = snapshot.readiness.items.find(candidate => candidate.id === selectedReadinessId.value)
    if (item) return { kind: 'readiness', target_id: item.id, label: item.title }
  }
  return { kind: 'trip', target_id: snapshot.trip_id, label: `${snapshot.plan.city}行程` }
}

async function saveDraft(): Promise<void> {
  if (!canWrite.value || !draftKind.value || !notebook.value && readOnly.value) return
  if (!draftText.value.trim()) {
    statusMessage.value = '请先填写要保存的内容。'
    statusKind.value = 'warning'
    return
  }
  const snapshot = props.snapshot
  const key = sourceKey(snapshot)
  const before = notebook.value
  const entrySourceVersionId = editingEntry.value?.source_trip_version_id ?? snapshot.trip_version_id
  const entrySourcePlanHash = editingEntry.value?.source_plan_hash ?? snapshot.plan_hash
  const input: SaveNotebookEntryInput = {
    expected_notebook_revision: before?.revision ?? 0,
    ...(editingEntry.value ? { id: editingEntry.value.id, expected_entry_revision: editingEntry.value.revision } : {}),
    kind: draftKind.value,
    text: draftText.value,
    completed: editingEntry.value?.completed ?? false,
    anchor: draftAnchor(snapshot, draftKind.value)
  }
  const previousIds = new Set(before?.entries.map(entry => entry.id) ?? [])
  savingEntryId.value = editingEntry.value?.id ?? 'new-entry'
  localWritePending.value = true
  statusMessage.value = '正在保存到本机…'
  statusKind.value = 'info'
  try {
    const result = await props.service.saveEntry(snapshot, input)
    if (!applyResultForSource(result, key)) return
    const persisted = findSavedEntry(result, input, previousIds, entrySourceVersionId, entrySourcePlanHash)
    if (persisted) {
      resetDraft()
      statusMessage.value = `已保存在本机修订 ${result.notebook!.revision}。`
      statusKind.value = 'success'
    } else {
      statusMessage.value = '暂未能从本机读回确认；输入仍保留，请稍后重试。'
      statusKind.value = 'warning'
    }
  } catch {
    statusMessage.value = '本机保存没有完成；原有记录未被覆盖，输入仍保留。'
    statusKind.value = 'error'
  } finally {
    savingEntryId.value = null
    localWritePending.value = false
  }
}

function findSavedEntry(
  result: NotebookReadResult,
  input: SaveNotebookEntryInput,
  previousIds: Set<string>,
  expectedSourceVersionId: string,
  expectedSourcePlanHash: string
): NotebookEntry | null {
  if (result.read_only) return null
  const saved = result.notebook?.entries.filter(entry => !entry.deleted) ?? []
  const candidates = input.id ? saved.filter(entry => entry.id === input.id) : saved.filter(entry => !previousIds.has(entry.id))
  return candidates.find(entry =>
    entry.kind === input.kind &&
    entry.text === input.text &&
    entry.completed === (input.completed ?? false) &&
    sameAnchor(entry.anchor, input.anchor) &&
    entry.source_trip_version_id === expectedSourceVersionId &&
    entry.source_plan_hash === expectedSourcePlanHash
  ) ?? null
}

function sameAnchor(left: NotebookEntry['anchor'], right: NotebookEntry['anchor']): boolean {
  return left.kind === right.kind && left.target_id === right.target_id && left.label === right.label
}

function resetDraft(): void {
  editingEntry.value = null
  draftKind.value = null
  draftText.value = ''
  selectedReadinessId.value = ''
}

function applyResultForSource(result: NotebookReadResult, expectedSource: string): boolean {
  if (sourceKey(props.snapshot) !== expectedSource || sourceMismatch.value) {
    statusMessage.value = '个人记录请求返回时行程来源已变化；结果没有应用到当前行程。'
    statusKind.value = 'warning'
    return false
  }
  readResult.value = result
  loadedSourceKey.value = expectedSource
  connectionActive.value = hasActiveMobileSession()
  if (result.warning) {
    statusMessage.value = '个人记录状态需要注意；没有把电脑状态升级为已处理。'
    statusKind.value = 'warning'
  }
  return true
}

async function toggleEntry(entry: NotebookEntry, event: Event): Promise<void> {
  const target = event.target
  if (!(target instanceof HTMLInputElement) || !canWrite.value || savingEntryId.value) return
  const completed = target.checked
  await mutateEntry(entry, async snapshot =>
    props.service.setEntryCompleted(snapshot, entry.id, completed, entry.revision),
    result => {
      const saved = result.notebook?.entries.find(item => item.id === entry.id)
      return Boolean(saved && !saved.deleted && saved.completed === completed && saved.revision >= entry.revision)
    },
    completed ? '已在本机保存个人完成标记。' : '已在本机恢复此待办。'
  )
}

async function toggleReadinessMark(item: SnapshotReadinessItem, event: Event): Promise<void> {
  const target = event.target
  if (!(target instanceof HTMLInputElement) || !canWrite.value || savingEntryId.value) return
  const checked = target.checked
  const existing = readinessTodoEntry(item)
  const snapshot = props.snapshot
  const key = sourceKey(snapshot)
  activeMarkerId.value = item.id
  localWritePending.value = true
  statusMessage.value = '正在保存本机个人标记…'
  statusKind.value = 'info'
  try {
    const result = existing
      ? await props.service.setEntryCompleted(snapshot, existing.id, checked, existing.revision)
      : checked
        ? await props.service.saveEntry(snapshot, {
            expected_notebook_revision: notebook.value?.revision ?? 0,
            kind: 'todo',
            text: `我已自行处理：${item.title}`,
            completed: true,
            anchor: { kind: 'readiness', target_id: item.id, label: item.title }
          })
        : readResult.value!
    if (!applyResultForSource(result, key)) return
    if (!checked && !existing) {
      statusMessage.value = '该事项尚无本机个人标记。'
      statusKind.value = 'info'
      return
    }
    const saved = readinessTodoEntry(item)
    if (!result.read_only && saved && saved.completed === checked) {
      statusMessage.value = checked ? '个人标记已保存在本机；电脑端准备状态未改变。' : '个人标记已在本机恢复；电脑端准备状态未改变。'
      statusKind.value = 'success'
    } else {
      statusMessage.value = '暂未能从本机读回确认；电脑端准备状态未改变。'
      statusKind.value = 'warning'
    }
  } catch {
    statusMessage.value = '本机个人标记没有保存成功；电脑端准备状态未改变。'
    statusKind.value = 'error'
  } finally {
    activeMarkerId.value = null
    localWritePending.value = false
  }
}

async function removeEntry(entry: NotebookEntry): Promise<void> {
  if (!canWrite.value || savingEntryId.value) return
  await mutateEntry(entry, snapshot => props.service.deleteEntry(snapshot, entry.id, entry.revision), result => {
    return result.notebook?.entries.some(item => item.id === entry.id && item.deleted) ?? false
  }, '已从当前列表移除；本机仍保留删除记录以维护修订历史。')
}

async function mutateEntry(
  entry: NotebookEntry,
  mutation: (snapshot: SnapshotPayload) => Promise<NotebookReadResult>,
  isPersisted: (result: NotebookReadResult) => boolean,
  successMessage: string
): Promise<void> {
  const snapshot = props.snapshot
  const key = sourceKey(snapshot)
  savingEntryId.value = entry.id
  localWritePending.value = true
  statusMessage.value = '正在保存到本机…'
  statusKind.value = 'info'
  try {
    const result = await mutation(snapshot)
    if (!applyResultForSource(result, key)) return
    if (!result.read_only && isPersisted(result)) {
      statusMessage.value = successMessage
      statusKind.value = 'success'
    } else {
      statusMessage.value = '本机暂未读回确认；电脑端事实没有改变。'
      statusKind.value = 'warning'
    }
  } catch {
    statusMessage.value = '本机保存没有完成；原有记录仍保留，电脑端状态没有改变。'
    statusKind.value = 'error'
  } finally {
    savingEntryId.value = null
    localWritePending.value = false
  }
}

async function backup(): Promise<void> {
  if (!canWrite.value || !notebook.value || backupPending.value || !connectionActive.value) return
  const snapshot = props.snapshot
  const key = sourceKey(snapshot)
  backupPendingRevision.value = notebook.value.revision
  backupPending.value = true
  statusMessage.value = `正在请求备份修订 ${backupPendingRevision.value}；本地编辑仍可继续。`
  statusKind.value = 'info'
  try {
    const result = await props.service.backupNotebook(snapshot)
    if (!applyResultForSource(result, key)) return
    if (result.warning) {
      statusMessage.value = result.receipt
        ? `已读到修订 ${result.receipt.revision} 的回执，但连接或确认状态发生变化；不能将本次操作视为当前连接已备份。个人记录仍保留。`
        : '没有取得电脑持久回执；电脑端是否已保存尚不确定，可以重试同一修订，本机个人记录仍保留。'
      statusKind.value = 'warning'
    } else if (result.is_current_revision_backed_up && result.notebook) {
      statusMessage.value = `电脑已保存当前个人记录修订 ${result.notebook.revision}。`
      statusKind.value = 'success'
    } else if (result.receipt && result.notebook && result.receipt.revision < result.notebook.revision) {
      statusMessage.value = `电脑已保存较早的修订 ${result.receipt.revision}；当前本机修订 ${result.notebook.revision} 尚未备份。`
      statusKind.value = 'warning'
    } else {
      statusMessage.value = result.warning
        ? '没有取得可确认的电脑备份回执；电脑端是否已保存尚不确定，个人记录已保留。'
        : '本次没有取得当前修订的持久回执；可重试备份，个人记录仍保留在本机。'
      statusKind.value = 'warning'
    }
  } catch {
    statusMessage.value = `修订 ${backupPendingRevision.value} 未取得可确认回执；电脑端是否已保存尚不确定，可重试同一修订。个人记录保留在本机。`
    statusKind.value = 'error'
  } finally {
    backupPending.value = false
    backupPendingRevision.value = null
    connectionActive.value = hasActiveMobileSession()
  }
}

function sourceContextLabel(entry: NotebookEntry): string {
  if (entry.source_trip_version_id === props.snapshot.trip_version_id && entry.source_plan_hash === props.snapshot.plan_hash) {
    return '记录于当前行程版本'
  }
  return '记录于较早行程版本'
}

function progressLabel(progress: string): string {
  return ({ pending: '待处理', completed: '电脑记录已完成', dismissed: '电脑记录已忽略', stale: '电脑资料已过期' } as Record<string, string>)[progress] || '状态未知'
}

function formatDateTime(value: string): string {
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? date.toLocaleString() : '未知'
}
</script>

<style scoped>
.notebook-card { margin-top: 14px; padding: 18px; border: 1px solid rgba(128, 111, 89, .18); border-radius: 18px; background: var(--journey-card); box-shadow: var(--journey-shadow); }
.notebook-heading, .subsection-heading, .editor-title-row, .readiness-note-heading, .notebook-entry { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.notebook-heading h2 { margin: 0; font: 700 20px/1.3 var(--journey-serif); }
.eyebrow { margin: 0 0 5px; color: var(--journey-muted); font-size: 11px; letter-spacing: .12em; }
.revision-pill { flex: 0 0 auto; padding: 6px 9px; border-radius: 999px; color: #5e655e; background: #efeee8; font-size: 11px; }
.notebook-intro { margin: 9px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.65; }
.notebook-loading, .notebook-empty, .backup-offline-note { margin: 12px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.6; }
.notebook-error, .notebook-warning { margin: 12px 0 0; padding: 11px 12px; border-radius: 11px; color: #805042; background: #fbede8; font-size: 12px; line-height: 1.65; }
.notebook-warning { color: #755c2f; background: #f8f0dc; }
.notebook-status { display: flex; align-items: center; gap: 8px; margin-top: 13px; color: #506057; font-size: 12px; }
.status-dot { flex: 0 0 8px; width: 8px; height: 8px; border-radius: 50%; background: #b8b2a6; }
.status-dot.saved { background: #4c8b69; }
.notebook-subsection { margin-top: 17px; padding-top: 15px; border-top: 1px solid #eee8de; }
.subsection-heading { align-items: flex-start; }
.subsection-heading h3, .notebook-editor h3, .backup-copy h3 { margin: 0; font: 700 15px/1.4 var(--journey-serif); }
.subsection-heading p { margin: 5px 0 0; color: var(--journey-muted); font-size: 11px; line-height: 1.55; }
.entry-list, .readiness-note-list { display: grid; gap: 9px; margin-top: 12px; }
.notebook-entry, .readiness-note-item, .readiness-entry { align-items: flex-start; padding: 11px; border: 1px solid #eee8de; border-radius: 13px; background: #fffefa; }
.entry-check { display: flex; flex: 0 0 25px; justify-content: center; padding-top: 2px; }
input[type="checkbox"] { width: 20px; height: 20px; accent-color: var(--journey-green); }
.entry-note-mark { display: grid; flex: 0 0 25px; place-items: center; width: 25px; height: 25px; border-radius: 9px; color: var(--journey-green-dark); background: #edf1e9; font-size: 11px; font-weight: 700; }
.entry-copy { min-width: 0; flex: 1 1 auto; }
.entry-kind { color: var(--journey-green-dark); font-size: 10px; font-weight: 700; }
.entry-copy p, .readiness-entry p { margin: 4px 0 0; color: #3d4942; font-size: 13px; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
.entry-copy small { display: block; margin-top: 6px; color: var(--journey-muted); font-size: 10px; }
.entry-actions { display: flex; flex: 0 0 auto; gap: 8px; }
.text-action { min-height: 36px; padding: 0 7px; border: 0; border-radius: 8px; color: var(--journey-green-dark); background: transparent; font: inherit; font-size: 11px; font-weight: 650; }
.text-action:hover { background: #edf1e9; }
.text-action.danger { color: #8c4334; }
.text-action:disabled { opacity: .5; }
.new-entry-actions, .editor-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 11px; }
.notebook-button { min-height: 42px; padding: 0 13px; border: 1px solid #cfc8bb; border-radius: 11px; font: inherit; font-size: 12px; font-weight: 650; }
.notebook-button.primary { color: white; border-color: var(--journey-green); background: var(--journey-green); }
.notebook-button.secondary { color: var(--journey-green-dark); background: transparent; }
.notebook-button:disabled { opacity: .48; cursor: not-allowed; }
.notebook-editor { margin-top: 13px; padding: 13px; border: 1px solid rgba(63, 102, 90, .22); border-radius: 14px; background: #f8f6f0; }
.editor-title-row { margin-bottom: 11px; }
.editor-title-row span { color: var(--journey-muted); font-size: 10px; }
.form-label { display: block; margin: 8px 0 5px; color: #505b54; font-size: 11px; font-weight: 650; }
.notebook-editor textarea, .notebook-editor select { box-sizing: border-box; width: 100%; min-height: 44px; padding: 10px 11px; border: 1px solid #d7d1c6; border-radius: 10px; color: var(--journey-ink); background: #fffefa; font: inherit; font-size: 13px; }
.notebook-editor textarea { resize: vertical; line-height: 1.55; }
.notebook-editor textarea:focus, .notebook-editor select:focus { outline: 2px solid rgba(63, 102, 90, .25); border-color: var(--journey-green); }
.anchor-context { margin: 6px 0 0; color: var(--journey-muted); font-size: 10px; }
.editor-actions .notebook-button { flex: 1 1 120px; }
.readiness-note-heading { align-items: flex-start; }
.readiness-note-heading > div { min-width: 0; display: grid; gap: 5px; }
.readiness-note-heading strong { font-size: 13px; line-height: 1.5; }
.readiness-note-heading small { color: var(--journey-muted); font-size: 10px; }
.personal-check-label { display: flex; flex: 0 0 auto; align-items: center; gap: 6px; min-height: 42px; color: var(--journey-green-dark); font-size: 11px; font-weight: 650; }
.readiness-entry-list { display: grid; gap: 7px; margin-top: 10px; padding-left: 9px; border-left: 2px solid #e5e1d6; }
.readiness-entry { display: flex; align-items: center; gap: 8px; padding: 8px; border: 0; background: #f7f4ed; }
.readiness-entry p { min-width: 0; flex: 1 1 auto; font-size: 11px; }
.readiness-entry .entry-actions { margin-left: auto; }
.old-entry-section { border-top-style: dashed; }
.old-entry { margin-top: 9px; background: #f8f5ee; }
.backup-panel { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 17px; padding: 13px; border: 1px solid rgba(63, 102, 90, .18); border-radius: 14px; background: rgba(63, 102, 90, .055); }
.backup-copy { min-width: 0; }
.backup-copy h3 { margin-bottom: 4px; }
.backup-copy p:not(.eyebrow) { margin: 0; color: #4f5d54; font-size: 11px; line-height: 1.55; }
.backup-copy small { display: block; margin-top: 5px; color: var(--journey-muted); font-size: 10px; }
.backup-button { flex: 0 0 auto; }
.notebook-status-message { margin: 12px 0 0; padding: 10px 11px; border-radius: 10px; font-size: 12px; line-height: 1.6; }
.notebook-status-message.success { color: #285646; background: #eaf3ed; }
.notebook-status-message.warning, .notebook-status-message.info { color: #6c5b3b; background: #f7f2e6; }
.notebook-status-message.error { color: #8c4334; background: #fbede8; }
.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
@media (max-width: 520px) {
  .notebook-card { padding: 15px; }
  .notebook-entry { align-items: flex-start; flex-wrap: wrap; }
  .entry-copy { width: calc(100% - 45px); }
  .entry-actions { margin-left: 33px; }
  .readiness-note-heading { flex-direction: column; }
  .personal-check-label { width: 100%; justify-content: flex-start; }
  .backup-panel { align-items: stretch; flex-direction: column; }
  .backup-button { width: 100%; }
}
</style>
