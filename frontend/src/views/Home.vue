<template>
  <div ref="homeContainer" class="home-container">
    <div class="journal-decoration" aria-hidden="true">
      <span class="contour contour-one"></span>
      <span class="contour contour-two"></span>
    </div>

    <!-- 页面标题 -->
    <div class="page-header">
      <p class="page-eyebrow">PERSONAL JOURNEY PLANNER</p>
      <h1 class="page-title">把想去的地方，<br />排成一段好走的旅程</h1>
      <p class="page-subtitle">从可信景点骨架出发，再确定住宿、餐食和出行准备。每一步都能看见依据，也允许你做最后决定。</p>
      <div class="hero-notes" aria-label="规划特点">
        <span>景点先行</span><span>住宿可比较</span><span>餐食有来源</span>
      </div>
    </div>

    <a-card class="form-card" :bordered="false">
      <a-form
        :model="formData"
        layout="vertical"
        @finish="handleSubmit"
      >
        <div class="form-intro">
          <p>新建旅程</p>
          <h2>从目的地和日期开始</h2>
        </div>

        <section
          v-if="showPlanningState"
          class="planning-state-card"
          data-testid="planning-state"
          role="status"
          aria-live="polite"
        >
          <div class="planning-state-heading">
            <div class="planning-state-copy">
              <p class="planning-state-eyebrow">{{ stateEyebrow }}</p>
              <h3>{{ stateTitle }}</h3>
              <p class="planning-state-message">{{ stateMessage }}</p>
            </div>
            <span v-if="requestStatusLabel" class="planning-state-tag">{{ requestStatusLabel }}</span>
          </div>

          <p v-if="currentRequest" class="planning-request-summary">
            {{ currentRequest.request_summary.city }} · {{ currentRequest.request_summary.start_date }} 至 {{ currentRequest.request_summary.end_date }}
          </p>

          <div v-if="continueHref && resultReady" class="planning-result-source">
            <p>{{ resultSourceMessage }}</p>
            <router-link
              :to="continueHref"
              class="planning-continue-link"
              data-testid="planning-continue-trip"
            >
              继续这份行程
              <span aria-hidden="true">→</span>
            </router-link>
          </div>

          <div v-if="showStateActions" class="planning-state-actions">
            <a-button
              v-if="canCheckRequest"
              data-testid="planning-check-again"
              :disabled="busy"
              @click="checkCurrentRequest"
            >
              {{ busy ? '正在核对…' : '继续核对状态' }}
            </a-button>
            <a-button
              v-if="canResendOriginal"
              data-testid="planning-resend-original"
              :disabled="busy"
              @click="resendOriginalRequest"
            >
              用原请求和原编号重试
            </a-button>
            <a-button
              v-if="canAcknowledgeNewRequest"
              data-testid="planning-new-request"
              :disabled="busy"
              @click="openNewRequestConfirmation"
            >
              新建另一份规划
            </a-button>
            <a-button
              v-if="pendingUnrecognized"
              data-testid="planning-discard-local-marker"
              :disabled="busy"
              @click="prepareUnknownMarkerDiscard"
            >
              整理本机旧记录
            </a-button>
          </div>
        </section>

        <!-- 第一步:目的地和日期 -->
        <div class="form-section">
          <div class="section-header">
            <span class="section-icon">01</span>
            <span class="section-title">目的地与日期</span>
          </div>

          <a-row :gutter="24">
            <a-col :xs="24" :md="8">
              <a-form-item name="city" :rules="[{ required: true, message: '请输入目的地城市' }]">
                <template #label>
                  <span class="form-label">目的地城市</span>
                </template>
                <a-input
                  v-model:value="formData.city"
                  placeholder="例如: 北京"
                  size="large"
                  class="custom-input"
                >
                  <template #prefix>
                    <span style="color: #1890ff;">🏙️</span>
                  </template>
                </a-input>
              </a-form-item>
            </a-col>
            <a-col :xs="24" :sm="12" :md="6">
              <a-form-item name="start_date" :rules="[{ required: true, message: '请选择开始日期' }]">
                <template #label>
                  <span class="form-label">开始日期</span>
                </template>
                <a-date-picker
                  v-model:value="formData.start_date"
                  style="width: 100%"
                  size="large"
                  class="custom-input"
                  placeholder="选择日期"
                />
              </a-form-item>
            </a-col>
            <a-col :xs="24" :sm="12" :md="6">
              <a-form-item name="end_date" :rules="[{ required: true, message: '请选择结束日期' }]">
                <template #label>
                  <span class="form-label">结束日期</span>
                </template>
                <a-date-picker
                  v-model:value="formData.end_date"
                  style="width: 100%"
                  size="large"
                  class="custom-input"
                  placeholder="选择日期"
                />
              </a-form-item>
            </a-col>
            <a-col :xs="24" :md="4">
              <a-form-item>
                <template #label>
                  <span class="form-label">旅行天数</span>
                </template>
                <div class="days-display-compact">
                  <span class="days-value">{{ formData.travel_days }}</span>
                  <span class="days-unit">天</span>
                </div>
              </a-form-item>
            </a-col>
          </a-row>
        </div>

        <!-- 第二步:偏好设置 -->
        <div class="form-section">
          <div class="section-header">
            <span class="section-icon">02</span>
            <span class="section-title">偏好设置</span>
          </div>

          <a-row :gutter="24">
            <a-col :xs="24" :md="8">
              <a-form-item name="transportation">
                <template #label>
                  <span class="form-label">交通方式</span>
                </template>
                <a-select v-model:value="formData.transportation" size="large" class="custom-select">
                  <a-select-option value="公共交通">🚇 公共交通</a-select-option>
                  <a-select-option value="自驾">🚗 自驾</a-select-option>
                  <a-select-option value="步行">🚶 步行</a-select-option>
                  <a-select-option value="混合">🔀 混合</a-select-option>
                </a-select>
              </a-form-item>
            </a-col>
            <a-col :xs="24" :md="8">
              <a-form-item name="accommodation">
                <template #label>
                  <span class="form-label">住宿偏好</span>
                </template>
                <a-select v-model:value="formData.accommodation" size="large" class="custom-select">
                  <a-select-option value="经济型酒店">💰 经济型酒店</a-select-option>
                  <a-select-option value="舒适型酒店">🏨 舒适型酒店</a-select-option>
                  <a-select-option value="豪华酒店">⭐ 豪华酒店</a-select-option>
                  <a-select-option value="民宿">🏡 民宿</a-select-option>
                </a-select>
              </a-form-item>
            </a-col>
            <a-col :xs="24" :md="8">
              <a-form-item name="preferences">
                <template #label>
                  <span class="form-label">旅行偏好</span>
                </template>
                <div class="preference-tags">
                  <a-checkbox-group v-model:value="formData.preferences" class="custom-checkbox-group">
                    <a-checkbox value="历史文化" class="preference-tag">🏛️ 历史文化</a-checkbox>
                    <a-checkbox value="自然风光" class="preference-tag">🏞️ 自然风光</a-checkbox>
                    <a-checkbox value="美食" class="preference-tag">🍜 美食</a-checkbox>
                    <a-checkbox value="购物" class="preference-tag">🛍️ 购物</a-checkbox>
                    <a-checkbox value="艺术" class="preference-tag">🎨 艺术</a-checkbox>
                    <a-checkbox value="休闲" class="preference-tag">☕ 休闲</a-checkbox>
                  </a-checkbox-group>
                </div>
              </a-form-item>
            </a-col>
          </a-row>
        </div>

        <!-- 第三步:额外要求 -->
        <div class="form-section">
          <div class="section-header">
            <span class="section-icon">03</span>
            <span class="section-title">额外要求</span>
          </div>

          <a-form-item name="free_text_input">
            <a-textarea
              v-model:value="formData.free_text_input"
              placeholder="请输入您的额外要求,例如:想去看升旗、需要无障碍设施、对海鲜过敏等..."
              :rows="3"
              size="large"
              class="custom-textarea"
            />
          </a-form-item>
        </div>

        <!-- 提交按钮 -->
        <a-form-item>
          <a-button
            type="primary"
            html-type="submit"
            :loading="busy"
            :disabled="startDisabled"
            size="large"
            block
            class="submit-button"
            data-testid="planning-start"
          >
            <template v-if="!busy">
              <span>开始规划</span>
              <span class="button-icon">→</span>
            </template>
            <template v-else>
              <span>正在确认请求...</span>
            </template>
          </a-button>
        </a-form-item>

        <div class="recent-request-entry">
          <a-button
            type="link"
            data-testid="planning-recent-toggle"
            :disabled="busy || pendingUnrecognized"
            @click="toggleRecentRequests"
          >
            {{ recentRequestsOpen ? '收起最近规划' : '找回最近的规划请求' }}
          </a-button>
          <p>仅在你主动打开时查询电脑上最近保存的 10 条请求。</p>
        </div>

        <section v-if="recentRequestsOpen" class="recent-request-list" aria-label="最近规划请求">
          <p v-if="recentRequestsLoading" class="recent-request-note">正在读取最近保存的请求…</p>
          <p v-else-if="recentRequestsError" class="recent-request-error" role="alert">{{ recentRequestsError }}</p>
          <p v-else-if="recentRequests.length === 0" class="recent-request-note">电脑上还没有可找回的规划请求。</p>
          <article v-for="item in recentRequests" :key="item.request_id" class="recent-request-item">
            <div class="recent-request-copy">
              <strong>{{ item.request_summary.city }} · {{ item.request_summary.start_date }} 至 {{ item.request_summary.end_date }}</strong>
              <span>{{ statusLabel(item.status) }}</span>
            </div>
            <a-button
              type="link"
              :data-testid="`planning-recent-request-${item.request_id}`"
              :disabled="busy || hasLocalPendingIntent"
              @click="openRecentRequest(item)"
            >
              查看状态
            </a-button>
          </article>
        </section>
      </a-form>
    </a-card>

    <a-modal
      :open="newRequestConfirmationOpen"
      title="新建另一份规划"
      :footer="null"
      @cancel="newRequestConfirmationOpen = false"
    >
      <p class="confirmation-copy">
        不会删除已保存的行程，也不会取消电脑上的请求。如果原请求仍在运行，它会继续处理；这里只清除此浏览器里的恢复提示。确认后，新提交会使用新的请求编号。
      </p>
      <div class="confirmation-actions">
        <a-button @click="newRequestConfirmationOpen = false">返回核对</a-button>
        <a-button
          type="primary"
          data-testid="planning-new-request-confirm"
          @click="acknowledgeAndStartNewRequest"
        >
          清除本机提示并新建
        </a-button>
      </div>
    </a-modal>

    <a-modal
      :open="unknownMarkerConfirmationOpen"
      title="整理本机恢复提示"
      :footer="null"
      @cancel="unknownMarkerConfirmationOpen = false"
    >
      <p class="confirmation-copy">
        只会删除当前浏览器里无法识别的恢复提示，不会取消电脑上的任何请求。删除前会再次确认这条本机记录没有变化。
      </p>
      <div class="confirmation-actions">
        <a-button @click="unknownMarkerConfirmationOpen = false">保留这条提示</a-button>
        <a-button
          type="primary"
          data-testid="planning-discard-local-marker-confirm"
          @click="confirmUnknownMarkerDiscard"
        >
          确认仅删除本机提示
        </a-button>
      </div>
    </a-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import { message } from 'ant-design-vue'
import {
  createPlanningRequest,
  generateTripPlan,
  getPlanningRequest,
  getPlanningRequestByKey,
  getPlanningRequestResult,
  healthCheck,
  listRecentPlanningRequests,
} from '@/services/api'
import {
  parsePlanningRequestDTO,
  PlanningRecoveryError,
  PlanningRequestRecoveryService,
} from '@/services/planning-request-recovery'
import { PlanningRequestPendingStore } from '@/planning/planning-request-store'
import type { StorageLike } from '@/planning/planning-request-store'
import type { PlanningRequestBody, PlanningRequestDTO, PlanningRequestStatus } from '@/types/planning-requests'
import type { TripFormData, TripPlanResponse } from '@/types'
import type { Dayjs } from 'dayjs'

const busy = ref(false)
const busyLabel = ref('')
const homeContainer = ref<HTMLElement | null>(null)
const readingResult = ref(false)
const currentRequest = ref<PlanningRequestDTO | null>(null)
const currentResult = ref<TripPlanResponse | null>(null)
const legacyResult = ref<TripPlanResponse | null>(null)
const notice = ref('')
const pendingKey = ref<string | null>(null)
const pendingUnrecognized = ref(false)
const storageUnavailable = ref(false)
const recentRequestSelected = ref(false)
const originalBodyAvailable = ref(false)
const postOutcomeUnknown = ref(false)
const recentRequestsOpen = ref(false)
const recentRequestsLoading = ref(false)
const recentRequestsError = ref('')
const recentRequests = ref<PlanningRequestDTO[]>([])
const newRequestConfirmationOpen = ref(false)
const unknownMarkerConfirmationOpen = ref(false)

let disposed = false
let operationGeneration = 0
let activeController: AbortController | null = null
let recentGeneration = 0

const planningApi = {
  healthCheck,
  createPlanningRequest,
  getPlanningRequestByKey,
  getPlanningRequest,
  listRecentPlanningRequests,
  getPlanningRequestResult,
  generateTripPlan,
}
// Defer the potentially throwing localStorage getter until the existing store
// handles it as unavailable. Never fall back to volatile storage for requests.
const browserStorage: StorageLike = {
  getItem: key => window.localStorage.getItem(key),
  setItem: (key, value) => window.localStorage.setItem(key, value),
  removeItem: key => window.localStorage.removeItem(key),
}
const recovery = new PlanningRequestRecoveryService({ api: planningApi, storage: browserStorage })
const pendingStore = new PlanningRequestPendingStore(browserStorage)

type FormState = Omit<TripFormData, 'start_date' | 'end_date'> & {
  start_date: Dayjs | null
  end_date: Dayjs | null
}

const formData = reactive<FormState>({
  city: '',
  start_date: null,
  end_date: null,
  travel_days: 1,
  transportation: '公共交通',
  accommodation: '经济型酒店',
  preferences: [],
  free_text_input: ''
})

const hasLocalPendingIntent = computed(() => Boolean(pendingKey.value || pendingUnrecognized.value || storageUnavailable.value))
const hasUnresolvedIntent = computed(() => hasLocalPendingIntent.value || recentRequestSelected.value)
const startDisabled = computed(() => busy.value || hasUnresolvedIntent.value)
const showPlanningState = computed(() => busy.value
  || Boolean(currentRequest.value)
  || Boolean(legacyResult.value)
  || Boolean(notice.value)
  || pendingUnrecognized.value
  || storageUnavailable.value)
const resultReady = computed(() => Boolean(
  (currentResult.value?.success && currentResult.value.data)
  || (legacyResult.value?.success && legacyResult.value.data),
))
const continueHref = computed(() => {
  if (currentRequest.value?.status === 'succeeded' && currentRequest.value.trip_id && resultReady.value) {
    return `/trips/${encodeURIComponent(currentRequest.value.trip_id)}`
  }
  if (legacyResult.value?.success && legacyResult.value.trip_id && legacyResult.value.data) {
    return `/trips/${encodeURIComponent(legacyResult.value.trip_id)}`
  }
  return ''
})
const resultSourceMessage = computed(() => {
  if (currentRequest.value?.version_no) {
    return `这是本次规划生成的原始行程版本（第 ${currentRequest.value.version_no} 版）。继续后会打开当前行程；后续酒店或餐食调整可能已经更新。`
  }
  return '这是本次规划生成的行程。继续后会打开当前行程；后续酒店或餐食调整可能已经更新。'
})
const requestStatusLabel = computed(() => currentRequest.value ? statusLabel(currentRequest.value.status) : '')
const stateEyebrow = computed(() => {
  if (pendingUnrecognized.value) return '需要确认'
  if (storageUnavailable.value) return '暂时无法保存'
  if (currentRequest.value) return '规划请求'
  if (legacyResult.value?.success) return '规划完成'
  if (busy.value) return '正在处理'
  return notice.value ? '规划状态' : ''
})
const stateTitle = computed(() => currentRequest.value?.request_summary.city
  || legacyResult.value?.data?.city
  || (busy.value ? '正在确认这次请求' : '尚未提交规划'))
const stateMessage = computed(() => {
  if (pendingUnrecognized.value) return '本机有一条无法识别的恢复提示。处理前不会删除它，也不会创建新规划。'
  if (storageUnavailable.value) return '无法读取本机恢复信息，因此暂时不能安全提交新的规划请求。'
  if (busy.value) return busyLabel.value || '正在核对请求状态…'
  if (notice.value) return notice.value
  if (legacyResult.value?.success) return '电脑使用兼容方式完成了本次规划。你可以查看结果，或在确认后开始另一份规划。'
  if (legacyResult.value) return legacyResult.value.message || '规划未能完成，请检查填写内容后重试。'
  if (!currentRequest.value) return ''

  switch (currentRequest.value.status) {
    case 'queued': return '请求已保存到电脑，正在等待开始。可以离开此页，稍后回来继续核对。'
    case 'running': return '电脑正在处理这份规划。当前只显示真实请求状态，不代表某个具体规划阶段。'
    case 'succeeded': return readingResult.value
      ? '规划已完成，正在读取本次绑定的结果。'
      : currentResult.value
        ? '规划已完成，已读取本次规划绑定的结果。'
        : '规划已完成，但本次绑定的结果暂时不可读取；恢复提示仍会保留。'
    case 'failed': return '这次规划未能完成。原请求不会自动重跑；你可以确认后再创建新规划。'
    case 'interrupted': return '电脑在这次规划完成前中断了处理。原请求不会自动重跑；确认后可创建新规划。'
    case 'cancelled': return '这次规划已结束。确认后可以创建新规划。'
  }
})
const canCheckRequest = computed(() => pendingUnrecognized.value
  ? false
  : Boolean(pendingKey.value || (recentRequestSelected.value && currentRequest.value)))
const canResendOriginal = computed(() => Boolean(pendingKey.value && originalBodyAvailable.value && postOutcomeUnknown.value))
const canAcknowledgeNewRequest = computed(() => Boolean((pendingKey.value || recentRequestSelected.value) && !pendingUnrecognized.value))
const showStateActions = computed(() => canCheckRequest.value || canResendOriginal.value || canAcknowledgeNewRequest.value || pendingUnrecognized.value)

const activeStatuses = new Set<PlanningRequestStatus>(['queued', 'running'])

function statusLabel(status: PlanningRequestStatus): string {
  switch (status) {
    case 'queued': return '排队中'
    case 'running': return '处理中'
    case 'succeeded': return '已完成'
    case 'failed': return '未完成'
    case 'interrupted': return '已中断'
    case 'cancelled': return '已结束'
  }
}

function beginOperation(): { generation: number; controller: AbortController } {
  activeController?.abort()
  const controller = new AbortController()
  activeController = controller
  operationGeneration += 1
  return { generation: operationGeneration, controller }
}

function operationIsCurrent(operation: { generation: number; controller: AbortController }): boolean {
  return !disposed && operationGeneration === operation.generation && !operation.controller.signal.aborted
}

function finishOperation(operation: { generation: number; controller: AbortController }): void {
  if (operationGeneration === operation.generation) activeController = null
}

function stopCurrentOperation(): void {
  operationGeneration += 1
  activeController?.abort()
  activeController = null
}

function scrollPlanningStateIntoView(): void {
  void nextTick(() => {
    if (disposed) return
    homeContainer.value?.querySelector<HTMLElement>('[data-testid="planning-state"]')
      ?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  })
}

function readLocalMarker(): void {
  const marker = pendingStore.read()
  pendingKey.value = marker.kind === 'pending' ? marker.value.key : null
  pendingUnrecognized.value = marker.kind === 'unrecognized'
  storageUnavailable.value = marker.kind === 'unavailable'
}

function frozenRequestBody(): PlanningRequestBody {
  const preferences = Object.freeze([...formData.preferences]) as unknown as string[]
  return Object.freeze({
    city: formData.city.trim(),
    start_date: formData.start_date!.format('YYYY-MM-DD'),
    end_date: formData.end_date!.format('YYYY-MM-DD'),
    travel_days: formData.travel_days,
    transportation: formData.transportation,
    accommodation: formData.accommodation,
    preferences,
    free_text_input: formData.free_text_input,
  }) as PlanningRequestBody
}

function terminalNotice(status: PlanningRequestStatus): string {
  switch (status) {
    case 'failed': return '这次规划未能完成。原请求不会自动重跑；确认后可开始新规划。'
    case 'interrupted': return '电脑在这次规划完成前中断了处理。原请求不会自动重跑；确认后可开始新规划。'
    case 'cancelled': return '这次规划已结束。确认后可开始新规划。'
    default: return ''
  }
}

function updateRequest(request: PlanningRequestDTO): void {
  currentRequest.value = request
  currentResult.value = null
  postOutcomeUnknown.value = false
  notice.value = terminalNotice(request.status)
}

async function readExactResult(
  request: PlanningRequestDTO,
  operation: { generation: number; controller: AbortController },
): Promise<void> {
  if (request.status !== 'succeeded' || !request.result_available) {
    notice.value = '规划已完成，但本次绑定的结果目前不可读取。恢复提示仍保留，可继续核对。'
    return
  }

  readingResult.value = true
  try {
    const result = await recovery.resultFor(request)
    if (!operationIsCurrent(operation)) return
    const exactVersionId = result.planning?.trip_version_id || null
    if (!result.success
      || !result.data
      || !request.trip_id
      || result.trip_id !== request.trip_id
      || !request.trip_version_id
      || exactVersionId !== request.trip_version_id) {
      notice.value = '规划已完成，但电脑返回的结果与本次绑定版本不一致。恢复提示仍保留，请继续核对。'
      currentResult.value = null
      return
    }
    currentResult.value = result
    notice.value = ''
  } catch {
    if (!operationIsCurrent(operation)) return
    currentResult.value = null
    notice.value = '规划已完成，但暂时无法读取本次绑定的结果。恢复提示仍保留；重新登录或连接后可继续核对。'
  } finally {
    if (operationIsCurrent(operation)) readingResult.value = false
  }
}

async function displayRequest(
  request: PlanningRequestDTO,
  operation: { generation: number; controller: AbortController },
): Promise<void> {
  if (!operationIsCurrent(operation)) return
  updateRequest(request)
  recentRequestSelected.value = false
  if (request.status === 'succeeded') await readExactResult(request, operation)
}

async function pollRequest(
  operation: { generation: number; controller: AbortController },
): Promise<void> {
  try {
    const outcome = await recovery.pollPending(
      operation.controller.signal,
      request => {
        if (!operationIsCurrent(operation)) return false
        updateRequest(request)
        return true
      },
    )
    if (!operationIsCurrent(operation)) return
    if (outcome.kind === 'terminal') {
      updateRequest(outcome.request)
      if (outcome.request.status === 'succeeded') await readExactResult(outcome.request, operation)
    } else if (outcome.kind === 'unknown') {
      notice.value = '暂时无法确认电脑上的最新状态。请求标记仍保留，不会自动重新提交；你可以继续核对。'
      postOutcomeUnknown.value = false
    }
  } catch {
    if (operationIsCurrent(operation)) {
      notice.value = '状态核对暂时中断。请求标记仍保留，不会自动重新提交；你可以稍后继续核对。'
      postOutcomeUnknown.value = false
    }
  } finally {
    if (operationIsCurrent(operation)) finishOperation(operation)
  }
}

function startPollingIfActive(request: PlanningRequestDTO, operation: { generation: number; controller: AbortController }): boolean {
  if (!activeStatuses.has(request.status) || !operationIsCurrent(operation)) return false
  void pollRequest(operation)
  return true
}

async function applyRecoveryResult(
  result: Awaited<ReturnType<PlanningRequestRecoveryService['recoverPending']>>,
  operation: { generation: number; controller: AbortController },
): Promise<boolean> {
  if (!operationIsCurrent(operation)) return false
  if (result.kind === 'none') {
    readLocalMarker()
    currentRequest.value = null
    return false
  }
  if (result.kind === 'aborted') return false
  if (result.kind === 'unrecognized') {
    pendingUnrecognized.value = true
    notice.value = ''
    return false
  }
  if (result.kind === 'storage_unavailable') {
    storageUnavailable.value = true
    notice.value = ''
    return false
  }
  if (result.kind === 'unknown') {
    pendingKey.value = result.pending.key
    pendingUnrecognized.value = false
    storageUnavailable.value = false
    currentResult.value = null
    postOutcomeUnknown.value = originalBodyAvailable.value && result.reason === 'not_found'
    notice.value = result.reason === 'not_found'
      ? '暂时没有查到这条请求。可能仍在提交途中；不会换编号或改用其他方式提交。可继续核对，或用本次页面保留的原请求再次重发。'
      : '暂时无法核对这条规划请求。恢复提示仍保留；连接恢复后可继续核对。'
    return false
  }

  pendingKey.value = result.pending.key
  pendingUnrecognized.value = false
  storageUnavailable.value = false
  postOutcomeUnknown.value = false
  await displayRequest(result.request, operation)
  return activeStatuses.has(result.request.status)
}

async function recoverExistingRequest(operation: { generation: number; controller: AbortController }): Promise<void> {
  busyLabel.value = '正在核对之前保存的请求…'
  const result = await recovery.recoverPending(operation.controller.signal)
  await applyRecoveryResult(result, operation)
}

async function restorePendingRequest(): Promise<void> {
  readLocalMarker()
  if (pendingUnrecognized.value || storageUnavailable.value || !pendingKey.value) return

  const operation = beginOperation()
  busy.value = true
  try {
    const result = await recovery.recoverPending(operation.controller.signal)
    if (!operationIsCurrent(operation)) return
    const shouldPoll = await applyRecoveryResult(result, operation)
    if (shouldPoll && currentRequest.value) {
      busy.value = false
      startPollingIfActive(currentRequest.value, operation)
      return
    }
  } catch {
    if (!operationIsCurrent(operation)) return
    notice.value = '暂时无法核对之前保存的规划请求。恢复提示仍保留；连接恢复后可继续核对。'
  } finally {
    if (operationIsCurrent(operation)) {
      busy.value = false
      busyLabel.value = ''
      if (!currentRequest.value || !activeStatuses.has(currentRequest.value.status)) finishOperation(operation)
    }
  }
}

// 监听日期变化，沿用原表单对日期范围和旅行天数的确定性校验。
watch([() => formData.start_date, () => formData.end_date], ([start, end]) => {
  if (start && end) {
    const days = end.diff(start, 'day') + 1
    if (days > 0 && days <= 30) {
      formData.travel_days = days
    } else if (days > 30) {
      message.warning('旅行天数不能超过30天')
      formData.end_date = null
    } else {
      message.warning('结束日期不能早于开始日期')
      formData.end_date = null
    }
  }
})

const handleSubmit = async (): Promise<void> => {
  if (startDisabled.value) return
  if (!formData.start_date || !formData.end_date) {
    message.error('请选择日期')
    return
  }

  const body = frozenRequestBody()
  const operation = beginOperation()
  busy.value = true
  busyLabel.value = '正在确认电脑连接并提交这次规划…'
  scrollPlanningStateIntoView()
  notice.value = ''
  currentRequest.value = null
  currentResult.value = null
  legacyResult.value = null
  recentRequestSelected.value = false
  postOutcomeUnknown.value = false
  originalBodyAvailable.value = false
  let remainsObserved = false

  try {
    const result = await recovery.start(body, operation.controller.signal)
    if (!operationIsCurrent(operation)) return
    if (result.mode === 'legacy') {
      legacyResult.value = result.result
      notice.value = result.result.success && result.result.data && result.result.trip_id
        ? ''
        : result.result.message || '规划未能完成，请检查填写内容后重试。'
      return
    }

    originalBodyAvailable.value = true
    readLocalMarker()
    updateRequest(result.request)
    if (result.request.status === 'succeeded') await readExactResult(result.request, operation)
    remainsObserved = startPollingIfActive(result.request, operation)
  } catch (error) {
    if (!operationIsCurrent(operation)) return
    readLocalMarker()
    if (error instanceof PlanningRecoveryError) {
      if (error.code === 'outcome_unknown' && pendingKey.value) {
        originalBodyAvailable.value = true
        postOutcomeUnknown.value = true
        currentRequest.value = null
      }
      notice.value = friendlyRecoveryError(error)
    } else {
      notice.value = '暂时无法完成这次规划请求。请检查电脑连接后再试。'
    }
  } finally {
    if (operationIsCurrent(operation)) {
      busy.value = false
      busyLabel.value = ''
      if (!remainsObserved) finishOperation(operation)
    }
  }
}

function friendlyRecoveryError(error: PlanningRecoveryError): string {
  switch (error.code) {
    case 'capability_unknown': return '暂时无法确认电脑是否可以接收规划。本次请求尚未提交；请检查连接后重试。'
    case 'worker_disabled': return '当前服务暂不可用，本次请求尚未提交。'
    case 'pending_exists': return '电脑上还有一条未处理的规划请求。先核对或明确放弃本机提示，再开始新规划。'
    case 'pending_unrecognized': return '本机有一条无法识别的恢复提示。处理前不会创建新规划。'
    case 'storage_unavailable': return '浏览器无法安全读取恢复提示，因此没有提交新请求。'
    case 'outcome_unknown': return '结果尚未确认：这次请求可能已经到达电脑。不会自动重试或换编号；请先核对状态。'
    case 'request_too_large': return '额外要求太长，暂时无法安全提交。请缩短内容后再试。'
    case 'invalid_request': return '请检查目的地、日期和偏好后重试。'
    case 'original_body_unavailable': return '本次页面没有保留原始请求内容，无法重发。请先核对原请求，或确认后新建。'
    case 'confirmation_required': return '请先明确确认是否放弃本机恢复提示。'
    case 'aborted': return '已停止本页的状态核对；电脑上的请求不会因此取消。'
    case 'conflict': return '这条请求编号已关联到不同内容。原记录保持不变，请先核对状态。'
    case 'request_not_found': return '暂时没有查到这条请求。不会自动新建或改用其他方式提交。'
    case 'result_not_available': return '这条规划尚无可读取的结果。恢复提示仍保留，可继续核对。'
    case 'request_replaced': return '本机恢复提示已变化，未继续操作。请重新核对后再决定。'
    case 'invalid_response': return '电脑返回的信息无法安全确认。恢复提示仍保留，请稍后继续核对。'
  }
}

async function checkCurrentRequest(): Promise<void> {
  if (busy.value || (!pendingKey.value && !(recentRequestSelected.value && currentRequest.value))) return
  const operation = beginOperation()
  busy.value = true
  busyLabel.value = '正在核对原请求状态…'
  notice.value = ''
  let remainsObserved = false
  try {
    if (pendingKey.value) {
      await recoverExistingRequest(operation)
      if (!operationIsCurrent(operation)) return
      remainsObserved = Boolean(currentRequest.value && activeStatuses.has(currentRequest.value.status))
      if (remainsObserved && currentRequest.value) startPollingIfActive(currentRequest.value, operation)
      return
    }

    const selected = currentRequest.value
    if (!selected) return
    const raw = await getPlanningRequest(selected.request_id)
    if (!operationIsCurrent(operation)) return
    const request = parsePlanningRequestDTO(raw)
    if (!request || request.request_id !== selected.request_id || request.server_id !== selected.server_id) {
      notice.value = '电脑返回的信息与这条最近请求不一致，未替换当前显示。'
      return
    }
    await displayRequest(request, operation)
    recentRequestSelected.value = true
    // Recent history has no recoverable local key. Each continuation is an
    // explicit read by request ID; never invent a key or write a marker.
  } catch {
    if (operationIsCurrent(operation)) notice.value = '暂时无法核对原请求。不会重新提交；连接恢复后可再次查看。'
  } finally {
    if (operationIsCurrent(operation)) {
      busy.value = false
      busyLabel.value = ''
      if (!remainsObserved) finishOperation(operation)
    }
  }
}

async function resendOriginalRequest(): Promise<void> {
  if (!canResendOriginal.value || busy.value) return
  const operation = beginOperation()
  busy.value = true
  busyLabel.value = '正在用本次页面保留的原请求核对…'
  notice.value = ''
  let remainsObserved = false
  try {
    const request = await recovery.retryOriginal(operation.controller.signal)
    if (!operationIsCurrent(operation)) return
    readLocalMarker()
    originalBodyAvailable.value = true
    postOutcomeUnknown.value = false
    updateRequest(request)
    if (request.status === 'succeeded') await readExactResult(request, operation)
    remainsObserved = startPollingIfActive(request, operation)
  } catch (error) {
    if (!operationIsCurrent(operation)) return
    readLocalMarker()
    if (error instanceof PlanningRecoveryError && error.code === 'outcome_unknown') postOutcomeUnknown.value = true
    notice.value = error instanceof PlanningRecoveryError
      ? friendlyRecoveryError(error)
      : '暂时无法核对原请求。恢复提示仍保留，请稍后重试。'
  } finally {
    if (operationIsCurrent(operation)) {
      busy.value = false
      busyLabel.value = ''
      if (!remainsObserved) finishOperation(operation)
    }
  }
}

async function toggleRecentRequests(): Promise<void> {
  if (recentRequestsOpen.value) {
    recentRequestsOpen.value = false
    recentRequestsLoading.value = false
    recentGeneration += 1
    return
  }
  recentRequestsOpen.value = true
  recentRequestsLoading.value = true
  recentRequestsError.value = ''
  recentGeneration += 1
  const generation = recentGeneration
  try {
    const items = await recovery.recentRequests()
    if (!disposed && generation === recentGeneration) recentRequests.value = items
  } catch {
    if (!disposed && generation === recentGeneration) recentRequestsError.value = '暂时无法读取电脑上最近保存的请求，请连接恢复后重试。'
  } finally {
    if (!disposed && generation === recentGeneration) recentRequestsLoading.value = false
  }
}

async function openRecentRequest(item: PlanningRequestDTO): Promise<void> {
  if (busy.value || hasLocalPendingIntent.value) return
  recentRequestSelected.value = true
  updateRequest(item)
  scrollPlanningStateIntoView()
  const operation = beginOperation()
  busy.value = true
  busyLabel.value = '正在按这条请求的编号核对状态…'
  try {
    const raw = await getPlanningRequest(item.request_id)
    if (!operationIsCurrent(operation)) return
    const request = parsePlanningRequestDTO(raw)
    if (!request || request.request_id !== item.request_id || request.server_id !== item.server_id) {
      notice.value = '电脑返回的信息与这条最近请求不一致，未替换当前显示。'
      return
    }
    await displayRequest(request, operation)
    recentRequestSelected.value = true
  } catch {
    if (operationIsCurrent(operation)) {
      recentRequestSelected.value = true
      notice.value = '暂时无法核对这条最近请求。不会重新提交；你可以稍后再次查看。'
    }
  } finally {
    if (operationIsCurrent(operation)) {
      busy.value = false
      busyLabel.value = ''
      finishOperation(operation)
    }
  }
}

function openNewRequestConfirmation(): void {
  newRequestConfirmationOpen.value = true
}

function acknowledgeAndStartNewRequest(): void {
  stopCurrentOperation()
  if (pendingKey.value) {
    try {
      recovery.abandonPending(pendingKey.value, true)
    } catch (error) {
      notice.value = error instanceof PlanningRecoveryError
        ? friendlyRecoveryError(error)
        : '未能整理本机恢复提示。原请求仍然保留。'
      newRequestConfirmationOpen.value = false
      return
    }
  }
  readLocalMarker()
  recentRequestSelected.value = false
  originalBodyAvailable.value = false
  currentRequest.value = null
  currentResult.value = null
  readingResult.value = false
  legacyResult.value = null
  postOutcomeUnknown.value = false
  notice.value = ''
  busy.value = false
  newRequestConfirmationOpen.value = false
}

function prepareUnknownMarkerDiscard(): void {
  const prepared = recovery.prepareUnrecognizedMarkerDiscard()
  if (prepared.kind === 'ready') unknownMarkerConfirmationOpen.value = true
  else notice.value = '没有找到需要整理的本机恢复提示。'
}

function confirmUnknownMarkerDiscard(): void {
  try {
    recovery.abandonUnrecognizedLocalMarker(true)
    readLocalMarker()
    originalBodyAvailable.value = false
    postOutcomeUnknown.value = false
    unknownMarkerConfirmationOpen.value = false
    notice.value = '已移除此浏览器中的旧恢复提示；电脑上的任何请求都未被取消。'
  } catch (error) {
    readLocalMarker()
    notice.value = error instanceof PlanningRecoveryError && error.code === 'request_replaced'
      ? '本机恢复提示在确认期间发生变化，未删除。请重新查看后再确认。'
      : '未能整理这条本机恢复提示；原内容保持不变。'
    unknownMarkerConfirmationOpen.value = false
  }
}

function stopAllWork(): void {
  disposed = true
  stopCurrentOperation()
  recentGeneration += 1
}

onBeforeRouteLeave(() => {
  stopAllWork()
})
onBeforeUnmount(stopAllWork)
onMounted(() => {
  void restorePendingRequest()
})
</script>

<style scoped>
.home-container {
  min-height: 100vh;
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  padding: 60px 20px;
  position: relative;
  overflow: hidden;
}

/* 背景装饰 */
.bg-decoration {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  overflow: hidden;
}

.circle {
  position: absolute;
  border-radius: 50%;
  background: rgba(255, 255, 255, 0.1);
  animation: float 20s infinite ease-in-out;
}

.circle-1 {
  width: 300px;
  height: 300px;
  top: -100px;
  left: -100px;
  animation-delay: 0s;
}

.circle-2 {
  width: 200px;
  height: 200px;
  top: 50%;
  right: -50px;
  animation-delay: 5s;
}

.circle-3 {
  width: 150px;
  height: 150px;
  bottom: -50px;
  left: 30%;
  animation-delay: 10s;
}

@keyframes float {
  0%, 100% {
    transform: translateY(0) rotate(0deg);
  }
  50% {
    transform: translateY(-30px) rotate(180deg);
  }
}

/* 页面标题 */
.page-header {
  text-align: center;
  margin-bottom: 50px;
  animation: fadeInDown 0.8s ease-out;
  position: relative;
  z-index: 1;
}

.icon-wrapper {
  margin-bottom: 20px;
}

.icon {
  font-size: 80px;
  display: inline-block;
  animation: bounce 2s infinite;
}

@keyframes bounce {
  0%, 100% {
    transform: translateY(0);
  }
  50% {
    transform: translateY(-20px);
  }
}

.page-title {
  font-size: 56px;
  font-weight: 800;
  color: #ffffff;
  margin-bottom: 16px;
  text-shadow: 3px 3px 6px rgba(0, 0, 0, 0.3);
  letter-spacing: 2px;
}

.page-subtitle {
  font-size: 20px;
  color: rgba(255, 255, 255, 0.95);
  margin: 0;
  font-weight: 300;
}

/* 表单卡片 */
.form-card {
  max-width: 1400px;
  margin: 0 auto;
  border-radius: 24px;
  box-shadow: 0 30px 80px rgba(0, 0, 0, 0.4);
  animation: fadeInUp 0.8s ease-out;
  position: relative;
  z-index: 1;
  backdrop-filter: blur(10px);
  background: rgba(255, 255, 255, 0.98) !important;
}

/* 表单分区 */
.form-section {
  margin-bottom: 32px;
  padding: 24px;
  background: linear-gradient(135deg, #f5f7fa 0%, #ffffff 100%);
  border-radius: 16px;
  border: 1px solid #e8e8e8;
  transition: all 0.3s ease;
}

.form-section:hover {
  box-shadow: 0 8px 24px rgba(102, 126, 234, 0.15);
  transform: translateY(-2px);
}

.section-header {
  display: flex;
  align-items: center;
  margin-bottom: 20px;
  padding-bottom: 12px;
  border-bottom: 2px solid #667eea;
}

.section-icon {
  font-size: 24px;
  margin-right: 12px;
}

.section-title {
  font-size: 18px;
  font-weight: 600;
  color: #333;
}

/* 表单标签 */
.form-label {
  font-size: 15px;
  font-weight: 500;
  color: #555;
}

/* 自定义输入框 */
.custom-input :deep(.ant-input),
.custom-input :deep(.ant-picker) {
  border-radius: 12px;
  border: 2px solid #e8e8e8;
  transition: all 0.3s ease;
}

.custom-input :deep(.ant-input:hover),
.custom-input :deep(.ant-picker:hover) {
  border-color: #667eea;
}

.custom-input :deep(.ant-input:focus),
.custom-input :deep(.ant-picker-focused) {
  border-color: #667eea;
  box-shadow: 0 0 0 3px rgba(102, 126, 234, 0.1);
}

/* 自定义选择框 */
.custom-select :deep(.ant-select-selector) {
  border-radius: 12px !important;
  border: 2px solid #e8e8e8 !important;
  transition: all 0.3s ease;
}

.custom-select:hover :deep(.ant-select-selector) {
  border-color: #667eea !important;
}

.custom-select :deep(.ant-select-focused .ant-select-selector) {
  border-color: #667eea !important;
  box-shadow: 0 0 0 3px rgba(102, 126, 234, 0.1) !important;
}

/* 天数显示 - 紧凑版 */
.days-display-compact {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 40px;
  padding: 8px 16px;
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  border-radius: 12px;
  color: white;
}

.days-display-compact .days-value {
  font-size: 24px;
  font-weight: 700;
  margin-right: 4px;
}

.days-display-compact .days-unit {
  font-size: 14px;
}

/* 偏好标签 */
.preference-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.custom-checkbox-group {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  width: 100%;
}

.preference-tag :deep(.ant-checkbox-wrapper) {
  margin: 0 !important;
  padding: 8px 16px;
  border: 2px solid #e8e8e8;
  border-radius: 20px;
  transition: all 0.3s ease;
  background: white;
  font-size: 14px;
}

.preference-tag :deep(.ant-checkbox-wrapper:hover) {
  border-color: #667eea;
  background: #f5f7ff;
}

.preference-tag :deep(.ant-checkbox-wrapper-checked) {
  border-color: #667eea;
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  color: white;
}

/* 自定义文本域 */
.custom-textarea :deep(.ant-input) {
  border-radius: 12px;
  border: 2px solid #e8e8e8;
  transition: all 0.3s ease;
}

.custom-textarea :deep(.ant-input:hover) {
  border-color: #667eea;
}

.custom-textarea :deep(.ant-input:focus) {
  border-color: #667eea;
  box-shadow: 0 0 0 3px rgba(102, 126, 234, 0.1);
}

/* 提交按钮 */
.submit-button {
  height: 56px;
  border-radius: 28px;
  font-size: 18px;
  font-weight: 600;
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  border: none;
  box-shadow: 0 8px 24px rgba(102, 126, 234, 0.4);
  transition: all 0.3s ease;
}

.submit-button:hover {
  transform: translateY(-2px);
  box-shadow: 0 12px 32px rgba(102, 126, 234, 0.5);
}

.submit-button:active {
  transform: translateY(0);
}

.button-icon {
  margin-right: 8px;
  font-size: 20px;
}

/* 动画 */
@keyframes fadeInDown {
  from {
    opacity: 0;
    transform: translateY(-30px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@keyframes fadeInUp {
  from {
    opacity: 0;
    transform: translateY(30px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@media (max-width: 768px) {
  .home-container { padding: 28px 10px; }
  .page-header { margin-bottom: 24px; }
  .icon { font-size: 52px; }
  .page-title { font-size: clamp(30px, 10vw, 44px); letter-spacing: 0; }
  :deep(.ant-card-body) { padding: 16px; }
  :deep(.ant-row) { row-gap: 0; }
  :deep(.ant-col) { max-width: 100%; flex: 0 0 100%; }
  :deep(.ant-input), :deep(.ant-select-selector), :deep(.ant-picker), .submit-button {
    min-height: 44px;
  }
}

/* 行旅计划 v1：东方旅行手账视觉覆盖 */
.home-container {
  width: min(1240px, 100%);
  min-height: calc(100vh - 170px);
  margin: 0 auto;
  padding: clamp(30px, 5vw, 72px) clamp(12px, 2vw, 24px);
  display: grid;
  grid-template-columns: minmax(390px, .86fr) minmax(620px, 1.14fr);
  align-items: start;
  gap: clamp(34px, 6vw, 84px);
  overflow: hidden;
  background: transparent;
}
.bg-decoration, .icon-wrapper { display: none; }
.journal-decoration { position: absolute; inset: 0; pointer-events: none; overflow: hidden; }
.contour { position: absolute; border: 1px solid rgba(63, 102, 90, .12); border-radius: 50%; transform: rotate(-12deg); }
.contour-one { width: 520px; height: 210px; left: -170px; bottom: 4%; }
.contour-two { width: 360px; height: 150px; right: -140px; top: 6%; border-color: rgba(199, 119, 74, .12); }
.page-header {
  position: sticky; top: 112px; z-index: 1;
  margin: 42px 0 0; text-align: left; animation: none;
}
.page-eyebrow {
  margin: 0 0 18px; color: var(--journey-terracotta);
  font-size: 11px; font-weight: 750; letter-spacing: .18em;
}
.page-title {
  margin: 0; color: var(--journey-ink); text-shadow: none;
  font: 700 clamp(38px, 3.7vw, 54px)/1.2 var(--journey-serif);
  letter-spacing: .025em; word-break: keep-all;
}
.page-subtitle {
  max-width: 460px; margin: 24px 0 0; color: var(--journey-muted);
  font-size: 16px; font-weight: 400; line-height: 1.9;
}
.hero-notes { display: flex; flex-wrap: wrap; gap: 9px; margin-top: 30px; }
.hero-notes span {
  padding: 8px 12px; border: 1px solid var(--journey-sand); border-radius: 999px;
  color: var(--journey-green-dark); background: rgba(255, 253, 248, .58); font-size: 12px;
}
.form-card {
  width: 100%; max-width: none; margin: 0; z-index: 1;
  border: 1px solid rgba(128, 111, 89, .22) !important;
  border-radius: 22px; background: var(--journey-card) !important;
  box-shadow: var(--journey-shadow); animation: none; backdrop-filter: none;
}
.form-card :deep(.ant-card-body) { padding: clamp(22px, 3vw, 38px); }
.form-intro { margin: 0 0 26px; }
.form-intro p { margin: 0 0 6px; color: var(--journey-terracotta); font-size: 12px; font-weight: 700; letter-spacing: .12em; }
.form-intro h2 { margin: 0; font: 700 clamp(24px, 2.2vw, 32px)/1.35 var(--journey-serif); color: var(--journey-ink); }
.form-section {
  margin-bottom: 22px; padding: 22px 0 8px; background: transparent;
  border: 0; border-top: 1px solid rgba(128, 111, 89, .18); border-radius: 0;
  transition: none;
}
.form-section:hover { box-shadow: none; transform: none; }
.section-header { margin-bottom: 18px; padding: 0; border: 0; gap: 10px; }
.section-icon {
  display: inline-grid; place-items: center; width: 28px; height: 28px; margin: 0;
  border-radius: 9px; color: #fff; background: var(--journey-terracotta);
  font-size: 11px; font-weight: 750;
}
.section-title { color: var(--journey-ink); font: 700 18px/1.3 var(--journey-serif); }
.form-label { color: #4f5a54; font-size: 13px; font-weight: 650; }
.custom-input :deep(.ant-input), .custom-input :deep(.ant-picker),
.custom-select :deep(.ant-select-selector), .custom-textarea :deep(.ant-input) {
  border: 1px solid rgba(128, 111, 89, .28) !important;
  border-radius: 12px !important; background: rgba(255, 255, 255, .72) !important;
}
.custom-input :deep(.ant-input:hover), .custom-input :deep(.ant-picker:hover),
.custom-select:hover :deep(.ant-select-selector), .custom-textarea :deep(.ant-input:hover) {
  border-color: var(--journey-green) !important;
}
.days-display-compact {
  height: 40px; color: var(--journey-green-dark); background: rgba(63, 102, 90, .08);
  border: 1px solid rgba(63, 102, 90, .20); border-radius: 12px;
}
.days-display-compact .days-value { font-size: 22px; }
.preference-tag { min-height: 40px; padding: 8px 12px !important; margin: 0 !important; border: 1px solid rgba(128,111,89,.25); border-radius: 999px; background: rgba(255,255,255,.68); }
.preference-tag:hover { border-color: var(--journey-green); color: var(--journey-green-dark); }
.submit-button {
  min-height: 54px; border: 0; border-radius: 14px; color: #fff;
  background: var(--journey-green); box-shadow: none; font-size: 16px; font-weight: 700;
}
.submit-button:hover { background: var(--journey-green-dark) !important; box-shadow: none; transform: translateY(-1px); }
.button-icon { margin-left: 8px; margin-right: 0; }

.planning-state-card {
  min-width: 0;
  margin: 0 0 24px;
  padding: 18px 20px;
  border: 1px solid rgba(63, 102, 90, .22);
  border-radius: 16px;
  background: rgba(63, 102, 90, .055);
}
.planning-state-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 14px; min-width: 0; }
.planning-state-copy { min-width: 0; }
.planning-state-eyebrow { margin: 0 0 5px; color: var(--journey-terracotta); font-size: 11px; font-weight: 750; letter-spacing: .08em; }
.planning-state-copy h3 { margin: 0; color: var(--journey-ink); font: 700 20px/1.35 var(--journey-serif); overflow-wrap: anywhere; }
.planning-state-message { margin: 8px 0 0; color: var(--journey-muted); font-size: 14px; line-height: 1.7; overflow-wrap: anywhere; }
.planning-state-tag { flex: 0 0 auto; padding: 5px 10px; border: 1px solid rgba(63, 102, 90, .2); border-radius: 999px; color: var(--journey-green-dark); background: rgba(255,255,255,.7); font-size: 12px; }
.planning-request-summary { margin: 12px 0 0; color: var(--journey-green-dark); font-size: 13px; overflow-wrap: anywhere; }
.planning-result-source { margin-top: 14px; padding-top: 13px; border-top: 1px solid rgba(128, 111, 89, .2); }
.planning-result-source p { margin: 0 0 11px; color: var(--journey-muted); font-size: 13px; line-height: 1.7; overflow-wrap: anywhere; }
.planning-continue-link { display: inline-flex; min-height: 44px; align-items: center; gap: 8px; padding: 0 13px; border-radius: 11px; color: #fff; background: var(--journey-green); font-size: 14px; font-weight: 700; text-decoration: none; }
.planning-continue-link:hover { color: #fff; background: var(--journey-green-dark); }
.planning-state-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
.planning-state-actions :deep(.ant-btn) { min-height: 44px; height: auto; max-width: 100%; white-space: normal; line-height: 1.4; }
.recent-request-entry { margin: -6px 0 0; text-align: center; }
.recent-request-entry :deep(.ant-btn) { min-height: 44px; white-space: normal; }
.recent-request-entry p { margin: 0; color: var(--journey-muted); font-size: 12px; line-height: 1.6; }
.recent-request-list { margin-top: 14px; border-top: 1px solid rgba(128, 111, 89, .18); }
.recent-request-note, .recent-request-error { margin: 12px 0 0; color: var(--journey-muted); font-size: 13px; line-height: 1.6; overflow-wrap: anywhere; }
.recent-request-error { color: #8c4334; }
.recent-request-item { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 12px 0; border-bottom: 1px solid rgba(128, 111, 89, .12); }
.recent-request-copy { display: flex; min-width: 0; flex-direction: column; gap: 4px; color: var(--journey-muted); font-size: 12px; }
.recent-request-copy strong { color: var(--journey-ink); font-size: 13px; font-weight: 650; overflow-wrap: anywhere; }
.recent-request-item :deep(.ant-btn) { min-height: 44px; flex: 0 0 auto; white-space: normal; }
.confirmation-copy { color: var(--journey-muted); line-height: 1.8; }
.confirmation-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; margin-top: 22px; }
.confirmation-actions :deep(.ant-btn) { min-height: 44px; height: auto; white-space: normal; }

@media (max-width: 960px) {
  .home-container { grid-template-columns: 1fr; gap: 30px; padding-top: 34px; }
  .page-header { position: relative; top: auto; max-width: 680px; margin: 0; }
  .page-title { font-size: clamp(36px, 7vw, 54px); }
  .page-subtitle { max-width: 660px; }
}
@media (max-width: 480px) {
  .home-container { min-height: auto; padding: 26px 4px 34px; gap: 26px; }
  .page-eyebrow { margin-bottom: 12px; font-size: 10px; }
  .page-title { font-size: clamp(32px, 10.5vw, 42px); line-height: 1.2; }
  .page-subtitle { margin-top: 16px; font-size: 14px; line-height: 1.75; }
  .hero-notes { margin-top: 20px; }
  .form-card { border-radius: 18px; }
  .form-card :deep(.ant-card-body) { padding: 20px 15px; }
  .form-intro { margin-bottom: 20px; }
  .form-intro h2 { font-size: 25px; }
  .form-section { padding-top: 20px; }
  .preference-tag { min-height: 44px; display: inline-flex; align-items: center; }
  .submit-button { min-height: 52px; }
  .planning-state-card { padding: 15px 13px; }
  .planning-state-heading { flex-direction: column; gap: 8px; }
  .planning-state-copy h3 { font-size: 19px; }
  .planning-state-actions :deep(.ant-btn) { flex: 1 1 100%; }
  .recent-request-item { align-items: flex-start; flex-direction: column; }
  .recent-request-item :deep(.ant-btn) { width: 100%; }
  .confirmation-actions { flex-direction: column-reverse; }
  .confirmation-actions :deep(.ant-btn) { width: 100%; }
}
</style>

