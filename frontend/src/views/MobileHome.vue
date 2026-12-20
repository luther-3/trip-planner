<template>
  <main class="mobile-home">
    <header class="mobile-heading">
      <span class="mobile-mark" aria-hidden="true">行</span>
      <p class="eyebrow">个人旅行伴侣</p>
      <h1>行旅计划</h1>
      <p class="subtitle">把完整行程保存到手机，离线也能查看。</p>
      <router-link class="inbox-entry" to="/mobile/inbox" data-testid="open-mobile-inbox">
        <span class="inbox-entry-mark" aria-hidden="true">收</span>
        <span class="inbox-entry-copy">
          <strong>资料收件箱</strong>
          <small>文字和截图先保存到本机，连接后再明确提交</small>
        </span>
        <span class="inbox-entry-arrow" aria-hidden="true">›</span>
      </router-link>
      <router-link class="inbox-entry backup-entry" to="/mobile/backup" data-testid="open-mobile-backup">
        <span class="inbox-entry-mark backup-entry-mark" aria-hidden="true">备</span>
        <span class="inbox-entry-copy">
          <strong>换机备份与恢复</strong>
          <small>导出个人资料文件，或从可信备份离线恢复</small>
        </span>
        <span class="inbox-entry-arrow" aria-hidden="true">›</span>
      </router-link>
    </header>

    <section class="offline-note" aria-label="离线使用说明">
      <span class="offline-icon" aria-hidden="true">◌</span>
      <div>
        <strong>已保存的行程可在本地打开</strong>
        <p>连接电脑只会在你主动查看或保存时发生；断网后仍可阅读已保存内容。</p>
      </div>
    </section>

    <section class="mobile-card connection-card" aria-labelledby="connection-title">
      <div class="section-heading">
        <div>
          <p class="eyebrow">连接自己的电脑</p>
          <h2 id="connection-title">连接电脑</h2>
        </div>
        <span class="connection-badge" :class="{ active: connectionActive }" data-testid="connection-state">
          {{ connectionActive ? '已连接' : settings ? '已记住电脑' : '未连接' }}
        </span>
      </div>

      <p class="connection-help">请先让电脑端服务运行，并确认手机和电脑位于可互访的本地网络。</p>

      <form class="connection-form" @submit.prevent="connect">
        <label for="computer-origin">电脑地址</label>
        <input
          id="computer-origin"
          v-model="serverOrigin"
          data-testid="computer-origin"
          :disabled="busy"
          type="url"
          inputmode="url"
          autocomplete="url"
          placeholder="http://192.168.1.20:8000"
          autocapitalize="off"
          spellcheck="false"
        />

        <label for="computer-password">电脑端共享密码</label>
        <input
          id="computer-password"
          v-model="password"
          data-testid="computer-password"
          :disabled="busy"
          type="password"
          autocomplete="off"
          placeholder="仅本次连接时使用"
        />

        <div class="connection-actions">
          <button class="primary-action" type="submit" :disabled="busy || !serverOrigin || !password">
            {{ connectionOperation === 'connect' ? '正在连接…' : '连接电脑' }}
          </button>
          <button class="secondary-action" type="button" :disabled="busy" @click="checkConnection">
            {{ connectionOperation === 'check' ? '正在核对…' : '检查连接' }}
          </button>
          <button v-if="connectionActive" class="secondary-action" type="button" :disabled="busy" @click="disconnect">
            {{ connectionOperation === 'disconnect' ? '正在断开…' : '断开连接' }}
          </button>
        </div>
      </form>

      <p v-if="statusMessage" class="status-message" :class="statusKind" role="status" aria-live="polite">
        {{ statusMessage }}
      </p>

      <div v-if="settings" class="saved-computer" data-testid="saved-computer">
        <div>
          <span>已保存的电脑地址</span>
          <strong>{{ settings.server_origin }}</strong>
          <small>配对于 {{ formatDateTime(settings.connected_at) }}</small>
        </div>
        <button class="forget-action" type="button" :disabled="busy" @click="forget">
          {{ connectionOperation === 'forget' ? '正在清除…' : '忘记电脑' }}
        </button>
      </div>
    </section>

    <section class="mobile-card workbench-card" aria-labelledby="online-workbench-title">
      <div class="section-heading">
        <div>
          <p class="eyebrow">电脑在线时使用</p>
          <h2 id="online-workbench-title">在线工作台</h2>
        </div>
      </div>
      <p class="connection-help">电脑在线时，可在 App 内完成规划和酒店选择；首次打开可能需要网页登录。完成后返回此页保存到手机。</p>
      <p class="workbench-help">断开 App 连接不会自动退出网页，请在工作台中退出网页登录。</p>
      <button
        class="primary-action workbench-action"
        type="button"
        data-testid="open-online-workbench"
        :disabled="busy || !connectionActive"
        @click="openWorkbench"
      >
        {{ connectionOperation === 'workbench' ? '正在核对并打开…' : '打开在线工作台' }}
      </button>
      <p v-if="!connectionActive" class="workbench-help" data-testid="workbench-connect-required">
        {{ settings ? '已保存这台电脑，但 App 当前未连接；请先连接电脑。' : '请先连接电脑，再打开在线工作台。' }}
      </p>
      <p v-if="workbenchMessage" class="status-message" :class="workbenchMessageKind" role="status" aria-live="polite">
        {{ workbenchMessage }}
      </p>
    </section>

    <section class="mobile-card trip-card" aria-labelledby="trips-title">
      <div class="section-heading">
        <div>
          <p class="eyebrow">本机持久保存</p>
          <h2 id="trips-title">离线行程</h2>
        </div>
        <span class="trip-count" data-testid="saved-trip-count">{{ localLoading ? '…' : savedTrips.length }}</span>
      </div>

      <p v-if="storageReadError" class="storage-error" role="alert">{{ storageReadError }}</p>
      <p v-else-if="invalidSnapshotCount > 0" class="storage-warning" data-testid="invalid-snapshot-warning">
        有 {{ invalidSnapshotCount }} 份无法校验的本地快照已跳过；其他有效行程仍可打开。
      </p>

      <p v-if="localLoading && !storageReadError" class="storage-loading" data-testid="saved-trips-loading" aria-live="polite">
        正在读取本机已保存的行程…
      </p>
      <div v-else-if="savedTrips.length" class="trip-list" data-testid="saved-trips">
        <article v-for="trip in savedTrips" :key="`${trip.server_id}/${trip.trip_id}`" class="trip-entry" data-testid="saved-trip-item">
          <div class="trip-entry-main">
            <strong>{{ trip.city }}</strong>
            <span>{{ formatDateRange(trip.start_date, trip.end_date) }}</span>
            <small>版本 {{ trip.version_no }} · 保存于 {{ formatDateTime(trip.saved_at) }}</small>
          </div>
          <router-link
            class="trip-open-action"
            :to="detailLocation(trip.server_id, trip.trip_id)"
            :aria-label="`打开离线行程：${trip.city}，版本 ${trip.version_no}`"
            data-testid="open-saved-trip"
          >
            打开行程
          </router-link>
        </article>
      </div>
      <div v-else-if="!storageReadError && !localLoading" class="empty-trips" data-testid="empty-trips">
        <span class="empty-icon" aria-hidden="true">旅</span>
        <strong>尚无已保存的离线行程</strong>
        <p>连接电脑后，主动查看并保存需要的行程；保存完成后会显示在这里。</p>
      </div>
    </section>

    <section class="mobile-card remote-card" aria-labelledby="computer-trips-title">
      <div class="section-heading">
        <div>
          <p class="eyebrow">按需读取，不会自动同步</p>
          <h2 id="computer-trips-title">电脑上的行程</h2>
        </div>
        <span v-if="remoteLoaded" class="trip-count" data-testid="remote-trip-count">
          {{ remoteTrips.length }} / {{ remoteTotal }}
        </span>
      </div>
      <p class="connection-help">先连接电脑，再点下方按钮。选择“保存到手机”后会校验快照并读回本地存储。</p>
      <button
        class="primary-action remote-load-action"
        type="button"
        :disabled="busy || !connectionActive"
        @click="() => loadComputerTrips()"
      >
        {{ remoteLoading ? '正在读取…' : '查看电脑行程' }}
      </button>

      <p v-if="remoteError" class="remote-error" data-testid="remote-trip-error" role="alert">{{ remoteError }}</p>
      <p v-else-if="remoteLoaded && remoteTrips.length === 0" class="remote-empty" data-testid="remote-trip-empty">
        这台电脑当前没有可保存的行程。
      </p>
      <div v-if="remoteTrips.length" class="trip-list remote-trip-list" data-testid="remote-trips">
        <article v-for="trip in remoteTrips" :key="`${trip.trip_id}/${trip.trip_version_id}`" class="trip-entry" data-testid="computer-trip-item">
          <div class="trip-entry-main">
            <strong>{{ trip.city }}</strong>
            <span>{{ formatDateRange(trip.start_date, trip.end_date) }}</span>
            <small>电脑版本 {{ trip.version_no }}</small>
          </div>
          <button
            class="trip-save-action"
            type="button"
            :disabled="busy"
            :data-testid="`save-trip-${trip.trip_id}-${trip.trip_version_id}`"
            @click="saveComputerTrip(trip)"
          >
            {{ downloadingKey === remoteTripKey(trip) ? '正在校验并保存…' : '保存到手机' }}
          </button>
        </article>
      </div>
      <button
        v-if="remoteLoaded && remoteTrips.length < remoteTotal"
        class="load-more-action"
        type="button"
        :disabled="busy"
        @click="loadComputerTrips(true)"
      >
        {{ remoteLoading ? '正在读取…' : '加载更多行程' }}
      </button>
    </section>
  </main>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import type { RouteLocationRaw } from 'vue-router'
import {
  checkComputerConnection,
  connectToComputer,
  disconnectFromComputer,
  forgetComputer,
  hasActiveMobileSession,
  readStoredComputer
} from '@/mobile/connection'
import { openOnlineWorkbench } from '@/mobile/online-workbench-browser'
import { MobileApiError } from '@/mobile/http'
import { listComputerTrips, downloadComputerTrip } from '@/mobile/snapshot-service'
import { createSnapshotStore, SnapshotStoreError } from '@/mobile/snapshot-store'
import { SnapshotValidationError } from '@/mobile/snapshot-validation'
import type { RemoteTripItem, SavedTripSummary } from '@/mobile/snapshot-types'
import type { MobileConnectionSettings } from '@/mobile/settings'

const serverOrigin = ref('')
const password = ref('')
const settings = ref<MobileConnectionSettings | null>(null)
const connectionActive = ref(false)
const connectionOperation = ref<'connect' | 'check' | 'disconnect' | 'forget' | 'workbench' | null>(null)
const statusMessage = ref('')
const statusKind = ref<'success' | 'error' | 'info'>('info')
const workbenchMessage = ref('')
const workbenchMessageKind = ref<'success' | 'error' | 'info'>('info')

const savedTrips = ref<SavedTripSummary[]>([])
const localLoading = ref(true)
const storageReadError = ref('')
const invalidSnapshotCount = ref(0)
const remoteTrips = ref<RemoteTripItem[]>([])
const remoteLoaded = ref(false)
const remoteTotal = ref(0)
const remoteLimit = ref(50)
const remoteLoading = ref(false)
const remoteError = ref('')
const downloadingKey = ref<string | null>(null)
const busy = computed(() => connectionOperation.value !== null || remoteLoading.value || downloadingKey.value !== null)

onMounted(async () => {
  connectionActive.value = hasActiveMobileSession()
  try {
    settings.value = await readStoredComputer()
    if (settings.value) serverOrigin.value = settings.value.server_origin
  } catch {
    showStatus('本地连接设置暂时无法读取；仍可在此页重新连接电脑。', 'error')
  }
  // Hydrate only from durable local storage. Never probe health/session or list
  // the computer automatically when the mobile shell starts or resumes.
  await refreshSavedTrips()
})

function showStatus(message: string, kind: 'success' | 'error' | 'info'): void {
  statusMessage.value = message
  statusKind.value = kind
}

function friendlyError(error: unknown): string {
  if (error instanceof SnapshotValidationError) return '电脑返回的快照未通过完整性与版本校验；已保存的有效版本保持不变。'
  if (error instanceof SnapshotStoreError) {
    if (error.code === 'invalid_snapshot') return '本机快照内容校验失败；其他有效行程不受影响。'
    if (error.code === 'snapshot_conflict') return '同一行程版本的本地内容不一致；原有快照已保留。'
    return '本机离线存储操作失败；原有有效版本未被替换。'
  }
  if (error instanceof SyntaxError) return '下载返回的快照格式无法读取；原有有效版本未被替换。'
  if (error instanceof MobileApiError) {
    if (error.code === 'mobile_reauth_required') return error.message
    if (error.code === 'mobile_session_invalid') return '连接已失效；电脑设置仍保留，请重新输入密码连接。'
    if (error.code === 'mobile_server_mismatch') return '电脑身份不匹配；原电脑设置已保留。若要切换，请先点“忘记电脑”。'
    return error.message
  }
  return error instanceof Error ? error.message : '操作失败，请稍后重试。'
}

async function refreshSavedTrips(): Promise<void> {
  try {
    const result = await createSnapshotStore().scan()
    savedTrips.value = result.trips
    invalidSnapshotCount.value = result.invalid_count
    storageReadError.value = ''
  } catch {
    // Keep the error distinct from an empty library: unreadable storage must
    // not be presented as “there are no saved trips”.
    savedTrips.value = []
    invalidSnapshotCount.value = 0
    storageReadError.value = '本机离线行程存储暂时无法读取；没有删除或覆盖任何快照。'
  } finally {
    localLoading.value = false
  }
}

async function connect(): Promise<void> {
  if (busy.value) return
  connectionOperation.value = 'connect'
  statusMessage.value = ''
  const secret = password.value
  password.value = ''
  try {
    settings.value = await connectToComputer(serverOrigin.value, secret)
    serverOrigin.value = settings.value.server_origin
    connectionActive.value = true
    remoteTrips.value = []
    remoteLoaded.value = false
    remoteTotal.value = 0
    remoteError.value = ''
    showStatus('电脑连接成功。点“查看电脑行程”后才会读取电脑上的行程。', 'success')
  } catch (error) {
    connectionActive.value = hasActiveMobileSession()
    showStatus(friendlyError(error), 'error')
  } finally {
    password.value = ''
    connectionOperation.value = null
  }
}

async function checkConnection(): Promise<void> {
  if (busy.value) return
  connectionOperation.value = 'check'
  statusMessage.value = ''
  try {
    const session = await checkComputerConnection()
    connectionActive.value = true
    showStatus(`连接有效，电脑身份已核对；有效期至 ${formatDateTime(session.expires_at)}。`, 'success')
  } catch (error) {
    connectionActive.value = hasActiveMobileSession()
    showStatus(friendlyError(error), error instanceof MobileApiError && error.code === 'mobile_reauth_required' ? 'info' : 'error')
  } finally {
    connectionOperation.value = null
  }
}

async function openWorkbench(): Promise<void> {
  if (busy.value || !connectionActive.value) return
  connectionOperation.value = 'workbench'
  workbenchMessage.value = ''
  let launchSettled = false
  let browserFinishedDuringLaunch = false
  const returnedMessage = '本机行程和资料仍保留，新行程可通过“查看电脑行程”保存。'
  try {
    await openOnlineWorkbench(() => {
      if (!launchSettled) {
        browserFinishedDuringLaunch = true
        return
      }
      showWorkbenchMessage(returnedMessage, 'info')
    })
    launchSettled = true
    showWorkbenchMessage(
      browserFinishedDuringLaunch
        ? returnedMessage
        : '已发起打开工作台。首次使用可能需要网页登录；电脑上的新行程需通过“查看电脑行程”保存到手机。',
      'info'
    )
  } catch (error) {
    launchSettled = true
    connectionActive.value = hasActiveMobileSession()
    showWorkbenchMessage(friendlyError(error), 'error')
  } finally {
    connectionOperation.value = null
  }
}

function showWorkbenchMessage(message: string, kind: 'success' | 'error' | 'info'): void {
  workbenchMessage.value = message
  workbenchMessageKind.value = kind
}

async function disconnect(): Promise<void> {
  if (busy.value) return
  connectionOperation.value = 'disconnect'
  statusMessage.value = ''
  try {
    await disconnectFromComputer()
    connectionActive.value = false
    remoteTrips.value = []
    remoteLoaded.value = false
    remoteTotal.value = 0
    showStatus('本次连接已从电脑端撤销；已记住的电脑设置和所有离线快照仍保留。', 'success')
  } catch (error) {
    connectionActive.value = hasActiveMobileSession()
    showStatus(friendlyError(error), 'error')
  } finally {
    connectionOperation.value = null
  }
}

async function forget(): Promise<void> {
  if (busy.value) return
  connectionOperation.value = 'forget'
  statusMessage.value = ''
  try {
    await forgetComputer()
    settings.value = null
    serverOrigin.value = ''
    password.value = ''
    connectionActive.value = false
    remoteTrips.value = []
    remoteLoaded.value = false
    remoteTotal.value = 0
    remoteError.value = ''
    showStatus('已从本机忘记这台电脑；已保存的离线行程不会删除。', 'success')
  } catch {
    showStatus('本地设置未能清除，原电脑信息仍保留。', 'error')
  } finally {
    connectionOperation.value = null
  }
}

async function loadComputerTrips(loadMore = false): Promise<void> {
  if (busy.value || !connectionActive.value) return
  remoteLoading.value = true
  remoteError.value = ''
  try {
    const offset = loadMore ? remoteTrips.value.length : 0
    const result = await listComputerTrips(offset, remoteLimit.value)
    if (settings.value?.server_id !== result.server_id) {
      throw new MobileApiError('电脑身份与当前记住的来源不一致，远端列表未采用。', undefined, 'mobile_server_mismatch')
    }
    if (loadMore) {
      const known = new Set(remoteTrips.value.map(remoteTripKey))
      remoteTrips.value = [...remoteTrips.value, ...result.items.filter(item => !known.has(remoteTripKey(item)))]
    } else {
      remoteTrips.value = result.items
    }
    remoteTotal.value = result.total
    remoteLoaded.value = true
    showStatus(`已从电脑读取 ${remoteTrips.value.length} / ${result.total} 个行程；尚未保存到手机。`, 'success')
  } catch (error) {
    remoteError.value = friendlyError(error)
    connectionActive.value = hasActiveMobileSession()
    showStatus(remoteError.value, 'error')
  } finally {
    remoteLoading.value = false
  }
}

async function saveComputerTrip(item: RemoteTripItem): Promise<void> {
  if (busy.value) return
  const previous = savedTrips.value.find(trip => trip.server_id === settings.value?.server_id && trip.trip_id === item.trip_id)
  const key = remoteTripKey(item)
  downloadingKey.value = key
  remoteError.value = ''
  showStatus(`正在下载并校验电脑版本 ${item.version_no}…`, 'info')
  try {
    const persistedRecord = await downloadComputerTrip(item)
    const persistedPayload = JSON.parse(persistedRecord.wire.payload_json) as Record<string, unknown>
    if (
      persistedRecord.storage_schema_version !== 1 ||
      persistedPayload.server_id !== settings.value?.server_id ||
      persistedPayload.trip_id !== item.trip_id ||
      persistedPayload.trip_version_id !== item.trip_version_id ||
      persistedPayload.version_no !== item.version_no ||
      persistedPayload.plan_hash !== item.plan_hash
    ) {
      throw new Error('本地存储读回与所选电脑版本不一致。')
    }
    await refreshSavedTrips()
    const persisted = savedTrips.value.find(trip =>
      trip.server_id === settings.value?.server_id &&
      trip.trip_id === item.trip_id &&
      trip.trip_version_id === item.trip_version_id &&
      trip.version_no === item.version_no
    )
    const latest = savedTrips.value.find(trip => trip.server_id === settings.value?.server_id && trip.trip_id === item.trip_id)
    if (storageReadError.value) {
      showStatus(`电脑版本 ${item.version_no} 已完成本机持久写入与读回；离线列表刷新失败，请稍后查看。`, 'error')
      return
    }
    if (persisted) {
      showStatus(`版本 ${item.version_no} 已校验并从本机存储读回。`, 'success')
    } else if (latest && latest.version_no > item.version_no) {
      showStatus(`电脑版本 ${item.version_no} 已校验并保存；本机已有更新的版本 ${latest.version_no}，离线列表优先显示较新版本。`, 'success')
    } else {
      showStatus(`版本 ${item.version_no} 已完成本机持久写入与读回；摘要列表暂未刷新到该版本。`, 'error')
    }
  } catch (error) {
    await refreshSavedTrips()
    const retained = savedTrips.value.find(trip => trip.server_id === settings.value?.server_id && trip.trip_id === item.trip_id)
    const context = storageReadError.value
      ? '本机存储当前无法读取，暂不能确认旧版本；没有主动删除任何快照。'
      : retained
      ? `原保存的版本 ${retained.version_no} 仍可打开。`
        : previous
          ? `上次扫描曾显示版本 ${previous.version_no}，但本次扫描未找到有效版本；暂不能确认它仍可打开。`
          : '这次下载没有写入有效快照。'
    const message = `${friendlyError(error)} ${context}`
    remoteError.value = message
    showStatus(message, 'error')
  } finally {
    downloadingKey.value = null
  }
}

function remoteTripKey(trip: Pick<RemoteTripItem, 'trip_id' | 'trip_version_id'>): string {
  return `${trip.trip_id}/${trip.trip_version_id}`
}

function detailLocation(serverId: string, tripId: string): RouteLocationRaw {
  return { name: 'MobileTripDetail', params: { serverId, tripId } }
}

function formatDateRange(start: string, end: string): string {
  return start === end ? formatTripDate(start) : `${formatTripDate(start)} – ${formatTripDate(end)}`
}

function formatTripDate(value: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  return match ? `${match[1]}年${Number(match[2])}月${Number(match[3])}日` : value
}

function formatDateTime(value: string): string {
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? date.toLocaleString() : '未知'
}
</script>

<style scoped>
.mobile-home {
  box-sizing: border-box;
  width: min(100%, 720px);
  min-height: 100vh;
  margin: 0 auto;
  padding: calc(22px + env(safe-area-inset-top)) 18px calc(28px + env(safe-area-inset-bottom));
}
.mobile-heading { position: relative; padding: 14px 0 22px 54px; }
.mobile-mark {
  position: absolute; top: 14px; left: 0; display: grid; place-items: center;
  width: 40px; height: 40px; border-radius: 13px; color: white;
  background: var(--journey-terracotta); font: 700 22px/1 var(--journey-serif);
}
.eyebrow { margin: 0 0 5px; color: var(--journey-muted); font-size: 11px; letter-spacing: .12em; }
.mobile-heading h1 { margin: 0; color: var(--journey-ink); font: 700 27px/1.2 var(--journey-serif); letter-spacing: .04em; }
.subtitle { margin: 7px 0 0; color: var(--journey-muted); font-size: 14px; }
.inbox-entry {
  display: flex; align-items: center; gap: 11px; min-height: 58px; margin: 17px 0 0;
  padding: 10px 12px; border: 1px solid rgba(63, 102, 90, .22); border-radius: 15px;
  color: var(--journey-ink); background: rgba(255, 253, 248, .82); text-decoration: none;
}
.inbox-entry:hover { color: var(--journey-green-dark); border-color: rgba(63, 102, 90, .48); }
.backup-entry { margin-top: 9px; }
.inbox-entry-mark.backup-entry-mark { background: var(--journey-terracotta); }
.inbox-entry-mark { display: grid; flex: 0 0 34px; place-items: center; width: 34px; height: 34px; border-radius: 11px; color: white; background: var(--journey-green); font: 700 15px/1 var(--journey-serif); }
.inbox-entry-copy { min-width: 0; display: grid; gap: 3px; }
.inbox-entry-copy strong { font-size: 13px; }
.inbox-entry-copy small { color: var(--journey-muted); font-size: 11px; line-height: 1.45; }
.inbox-entry-arrow { flex: 0 0 auto; margin-left: auto; color: var(--journey-green); font-size: 24px; line-height: 1; }
.offline-note {
  display: flex; align-items: flex-start; gap: 12px; padding: 15px 16px;
  border: 1px solid rgba(63, 102, 90, .16); border-radius: 16px;
  background: rgba(63, 102, 90, .07);
}
.offline-icon { display: grid; place-items: center; flex: 0 0 28px; height: 28px; border-radius: 50%; color: white; background: var(--journey-green); font-size: 20px; }
.offline-note strong { display: block; font-size: 14px; }
.offline-note p { margin: 4px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.6; }
.mobile-card { margin-top: 16px; padding: 19px; border: 1px solid rgba(128, 111, 89, .18); border-radius: 20px; background: var(--journey-card); box-shadow: var(--journey-shadow); }
.section-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.section-heading h2 { margin: 0; font: 700 19px/1.3 var(--journey-serif); }
.connection-badge { flex: 0 0 auto; padding: 6px 10px; border-radius: 999px; color: #786d5f; background: #f2ece1; font-size: 12px; }
.connection-badge.active { color: #29483f; background: #e2eee7; }
.connection-help { margin: 11px 0 18px; color: var(--journey-muted); font-size: 13px; line-height: 1.6; }
.connection-form { display: grid; gap: 8px; }
.connection-form label { margin-top: 5px; color: #505b54; font-size: 13px; font-weight: 650; }
.connection-form input {
  box-sizing: border-box; width: 100%; min-height: 48px; padding: 0 13px;
  border: 1px solid #d7d1c6; border-radius: 12px; color: var(--journey-ink);
  background: #fffefa; font: inherit; font-size: 15px; outline: none;
}
.connection-form input:focus { border-color: var(--journey-green); box-shadow: 0 0 0 3px rgba(63, 102, 90, .11); }
.connection-form input::placeholder { color: #a5a197; }
.connection-actions { display: flex; flex-wrap: wrap; gap: 9px; margin-top: 8px; }
.connection-actions button, .forget-action, .primary-action, .trip-save-action, .trip-open-action {
  min-height: 46px; padding: 0 15px; border: 1px solid #cfc8bb; border-radius: 12px;
  color: var(--journey-green-dark); background: transparent; font: inherit; font-size: 14px; font-weight: 650;
}
button { cursor: pointer; }
button:disabled { opacity: .52; cursor: not-allowed; }
.connection-actions .primary-action, .primary-action {
  color: white; border-color: var(--journey-green); background: var(--journey-green);
}
.connection-actions .primary-action:disabled, .primary-action:disabled { color: white; background: #82958b; }
.status-message { margin: 13px 0 0; padding: 11px 12px; border-radius: 11px; font-size: 13px; line-height: 1.6; }
.status-message.success { color: #285646; background: #eaf3ed; }
.status-message.error { color: #8c4334; background: #fbede8; }
.status-message.info { color: #665b46; background: #f6f1e5; }
.saved-computer { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 16px; padding-top: 15px; border-top: 1px solid #eee8de; }
.saved-computer > div { min-width: 0; display: grid; gap: 4px; }
.saved-computer span { color: var(--journey-muted); font-size: 11px; }
.saved-computer strong { overflow-wrap: anywhere; font-size: 13px; font-weight: 650; }
.saved-computer small { color: var(--journey-muted); font-size: 11px; line-height: 1.5; }
.forget-action { flex: 0 0 auto; min-height: 44px; padding: 0 11px; color: #8c4334; border-color: #e5c9bf; font-size: 12px; }
.trip-count { display: grid; place-items: center; width: 28px; height: 28px; border-radius: 50%; color: #696e65; background: #f0ede5; font-size: 12px; }
.empty-trips { display: grid; justify-items: center; padding: 28px 12px 13px; text-align: center; }
.empty-icon { display: grid; place-items: center; width: 50px; height: 50px; border-radius: 17px; color: var(--journey-green); background: #edf1e9; font: 700 22px/1 var(--journey-serif); }
.empty-trips strong { margin-top: 13px; font-size: 14px; }
.empty-trips p, .remote-empty { max-width: 360px; margin: 7px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.65; }
.storage-error, .storage-warning, .remote-error { padding: 11px 12px; border-radius: 11px; font-size: 13px; line-height: 1.6; }
.storage-error, .remote-error { color: #8c4334; background: #fbede8; }
.storage-warning { color: #735d30; background: #f8f0dc; }
.storage-loading { margin: 14px 0 0; color: var(--journey-muted); font-size: 13px; }
.remote-load-action { width: 100%; }
.trip-list { display: grid; gap: 10px; margin-top: 14px; }
.trip-entry { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 13px; border: 1px solid #e7e0d4; border-radius: 14px; background: #fffefa; }
.trip-entry-main { min-width: 0; display: grid; gap: 5px; }
.trip-entry-main strong { font: 700 16px/1.35 var(--journey-serif); }
.trip-entry-main span { color: #4e5a53; font-size: 13px; }
.trip-entry-main small { color: var(--journey-muted); font-size: 11px; line-height: 1.45; }
.trip-save-action { flex: 0 0 auto; min-height: 44px; padding: 0 12px; color: var(--journey-green-dark); border-color: rgba(63, 102, 90, .4); }
.load-more-action { width: 100%; min-height: 44px; margin-top: 12px; border: 1px solid #cfc8bb; border-radius: 12px; color: var(--journey-green-dark); background: transparent; font: inherit; font-size: 13px; font-weight: 650; }
.trip-open-action { display: inline-flex; flex: 0 0 auto; align-items: center; justify-content: center; min-height: 44px; padding: 0 12px; color: white; border-color: var(--journey-green); background: var(--journey-green); text-decoration: none; }
.trip-open-action:hover { color: white; background: var(--journey-green-dark); }
.remote-card { margin-bottom: 14px; }
.workbench-action { width: 100%; min-height: 46px; }
.workbench-help { margin: 10px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.6; }
@media (max-width: 420px) {
  .mobile-home { padding-right: 12px; padding-left: 12px; }
  .mobile-card { padding: 16px; }
  .connection-actions button { flex: 1 1 42%; padding: 0 9px; }
  .saved-computer { align-items: flex-start; flex-direction: column; }
  .forget-action { align-self: flex-end; }
  .trip-entry { align-items: flex-start; flex-direction: column; }
  .trip-save-action, .trip-open-action { align-self: stretch; width: 100%; box-sizing: border-box; }
}
</style>
