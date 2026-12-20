<template>
  <main class="ticket-page">
    <a-page-header title="🎫 景点预约票务" sub-title="证据约束的准备信息，不自动预约或购票" @back="router.back" />
    <a-alert v-if="error" type="error" :message="error" data-testid="ticket-action-error" />
    <a-alert v-if="message" type="success" :message="message" />
    <a-spin v-if="loading" />
    <a-result v-if="run && ['queued','running'].includes(run.status)" status="info" title="正在研究票务规则" />
    <a-alert
      v-if="run && terminalRunMessage"
      type="warning"
      show-icon
      :message="terminalRunMessage"
      data-testid="ticket-run-state"
    />
    <template v-if="!run && !loading">
      <a-empty :description="runNotFound ? '指定的票务记录不可用' : '尚未生成票务准备信息'" />
      <a-button
        type="primary"
        :loading="creating"
        :disabled="creating"
        data-testid="ticket-create"
        @click="create({ omitAudit: runNotFound })"
      >{{ runNotFound ? '按当前行程版本重新研究' : '研究预约票务' }}</a-button>
    </template>
    <template v-if="run">
      <a-button
        v-if="canRecoverRun"
        type="primary"
        :loading="creating"
        :disabled="creating"
        data-testid="ticket-retry-current-version"
        @click="create({ omitAudit: true })"
      >{{ creating ? '正在重新研究…' : '按当前行程版本重新研究' }}</a-button>
      <a-button
        v-if="['ready','partial','review_required'].includes(run.status)"
        type="primary"
        :loading="readinessBusy"
        :disabled="creating || readinessBusy"
        @click="updateReadiness"
      >更新出行准备清单</a-button>
      <a-button
        v-if="['ready','partial','review_required'].includes(run.status)"
        :loading="creating"
        :disabled="creating"
        data-testid="ticket-rerun"
        @click="create({ omitAudit: true })"
      >重新研究票务</a-button>
      <a-alert v-if="run.issues?.length" type="warning" message="有待人工核查的问题" show-icon />
      <a-card v-for="issue in run.issues || []" :key="issue.id" class="issue-card" size="small"><span>{{ issue.kind }} · {{ issue.target_pointer || '' }}</span><a-button size="small" @click="resolve(issue.id)">标记已核查</a-button></a-card>
      <a-card v-for="item in run.items" :key="item.id" class="ticket-card" :title="`${item.visit_date} · ${item.target_label}`">
        <a-tag :color="isExpired(item) ? 'orange' : item.status === 'confirmed' ? 'green' : item.status === 'conflict' ? 'red' : 'orange'" data-testid="ticket-item-status">{{ isExpired(item) ? '状态未知' : item.status }}</a-tag>
        <a-alert
          v-if="isExpired(item)"
          type="warning"
          show-icon
          message="这条信息的核查有效期已过，请重新研究/核查。"
          data-testid="ticket-evidence-expired"
        />
        <p>类型：{{ item.requirement }}　实名：{{ item.real_name_status }}</p>
        <p v-if="item.official_open_at && !isExpired(item)">官方开放：{{ format(item.official_open_at) }}</p>
        <p v-if="item.official_deadline && !isExpired(item)">官方截止：{{ format(item.official_deadline) }}</p>
        <p v-if="item.suggested_check_at && !isExpired(item)">建议检查（不是官方截止）：{{ format(item.suggested_check_at) }}</p>
        <p v-if="item.release_rule?.daily_time && !isExpired(item)">放票时间：{{ item.release_rule.daily_time }}（日期需继续核查）</p>
        <p v-if="item.materials.length">材料类型：{{ item.materials.join('、') }}</p>
        <a :href="item.official_url" target="_blank" rel="noopener,noreferrer" v-if="item.official_url">打开可信入口</a>
        <a-collapse v-if="item.evidence?.length" class="evidence"><a-collapse-panel key="e" header="查看证据摘要"><p v-for="e in item.evidence" :key="e.id || e.source_ref">{{ e.source_ref }} · {{ e.excerpt }}</p></a-collapse-panel></a-collapse>
        <a-form class="evidence-form" @submit.prevent="submitEvidence(item)">
          <a-textarea v-model:value="forms[item.id].text" :rows="3" placeholder="粘贴官方文本（不要包含证件号码）" />
          <a-input v-model:value="forms[item.id].source_url" placeholder="官方页面 URL（可选）" />
          <a-button html-type="submit" size="small">提交证据并重新研究</a-button>
        </a-form>
      </a-card>
    </template>
  </main>
</template>
<script setup lang="ts">
import { computed, reactive, ref, onMounted, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { addTicketEvidence, createReadinessRun, createTicketRun, getCurrentTickets, getTicketRun, listTicketIssues, listTripVersions, resolveTicketIssue } from '@/services/api'
import type { TicketItem, TicketRun } from '@/types/tickets'
import { createIdempotencyKey } from '@/utils/idempotency'
const route = useRoute()
const router = useRouter()
const run = ref<TicketRun>()
const loading = ref(true)
const creating = ref(false)
const readinessBusy = ref(false)
const error = ref('')
const message = ref('')
const runNotFound = ref(false)
const disposed = ref(false)
const forms = reactive<Record<string, { text: string; source_url: string }>>({})
let timer: number | undefined
let loadGeneration = 0

const format = (value?: string) => value ? new Date(value).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' }) : ''
const canRecoverRun = computed(() => Boolean(run.value && ['failed', 'cancelled', 'stale'].includes(run.value.status)))
const terminalRunMessage = computed(() => {
  if (run.value?.status === 'failed') return '票务研究失败，未能生成可靠结果。你可以按当前行程版本重新研究。'
  if (run.value?.status === 'cancelled') return '票务研究已取消；如仍需要，可以按当前行程版本重新研究。'
  if (run.value?.status === 'stale') return '这份票务结果对应旧行程版本，不能用于当前行程。请按当前版本重新研究。'
  return ''
})

function stopPolling() {
  if (timer !== undefined) window.clearTimeout(timer)
  timer = undefined
}

function invalidateLoads() {
  loadGeneration += 1
  stopPolling()
}

function isCurrentLoad(generation: number): boolean {
  return !disposed.value && generation === loadGeneration
}

function ticketErrorMessage(cause: unknown, fallback: string): string {
  const failure = cause as {
    isAxiosError?: boolean
    response?: { status?: number; data?: { detail?: string | { error_code?: string } } }
  }
  const response = failure?.response
  const status = response?.status
  const detail = response?.data?.detail
  const code = typeof detail === 'object' && detail ? detail.error_code : undefined

  if (code === 'ticket_version_conflict') return '行程版本已变化，当前请求未创建。请再次按当前版本重试。'
  if (code === 'ticket_audit_incompatible') return '原行程核查结果已不适用于当前版本；请按当前行程版本重新研究。'
  if (code === 'ticket_disabled') return '票务研究当前未启用，请稍后再试。'
  if (code === 'ticket_run_not_found') return '这条票务记录不存在或已不可用，可按当前行程版本重新研究。'
  if (status === 401) return '登录状态已失效，请重新登录后再试。'
  if (status === 403) return '当前账号无权执行此操作。'
  if (status === 404) return '请求的票务资料不存在，请刷新后重试。'
  if (status === 409) return '票务资料与当前行程不一致，请刷新后按当前版本重试。'
  if (status === 400) return '票务请求未被接受，请刷新页面后重试。'
  if (status === 429) return '票务请求过于频繁，请稍后再试。'
  if (status !== undefined && status >= 500) return '票务服务暂时不可用，请稍后重试。'
  if (status !== undefined && status >= 400) return `请求未能完成（${status}），请检查票务信息后重试。`
  if (failure?.isAxiosError && !response) return '网络连接失败，请检查网络后重试。'
  return cause instanceof Error ? cause.message : fallback
}

function isExpired(item: TicketItem): boolean {
  return Boolean((item as TicketItem & { is_expired?: boolean }).is_expired)
}

async function load(requestedRunId = String(route.query.run || '')) {
  if (disposed.value) return
  stopPolling()
  const generation = ++loadGeneration
  const firstLoad = !run.value
  if (firstLoad) loading.value = true
  error.value = ''
  runNotFound.value = false
  const tripId = String(route.params.tripId)
  try {
    const next = requestedRunId
      ? await getTicketRun(requestedRunId)
      : await getCurrentTickets(tripId)
    if (!isCurrentLoad(generation)) return
    if (next.trip_id !== tripId) throw new Error('票务记录与当前行程不匹配，请从当前行程重新研究')
    // The template reads forms[item.id] as soon as a run is rendered. Seed
    // those entries before publishing the run, with no async gap in between.
    for (const item of next.items) forms[item.id] ||= { text: '', source_url: '' }
    run.value = next
    try {
      const issues = (await listTicketIssues('open', next.id)).issues || []
      if (!isCurrentLoad(generation)) return
      if (run.value?.id === next.id) run.value.issues = issues
    } catch (cause) {
      if (!isCurrentLoad(generation)) return
      error.value = ticketErrorMessage(cause, '读取待核查问题失败，请稍后重试。')
    }
    if (!isCurrentLoad(generation)) return
    if (['queued', 'running'].includes(next.status)) {
      timer = window.setTimeout(() => {
        if (isCurrentLoad(generation)) void load(requestedRunId)
      }, 1200)
    }
  } catch (cause) {
    if (!isCurrentLoad(generation)) return
    if ((cause as { response?: { status?: number } })?.response?.status === 404) {
      if (requestedRunId) {
        run.value = undefined
        runNotFound.value = true
        error.value = '指定的票务研究记录不存在或已失效，可按当前行程版本重新研究。'
      } else {
        run.value = undefined
      }
    } else {
      error.value = ticketErrorMessage(cause, '读取票务信息失败，请稍后重试。')
    }
  } finally {
    if (isCurrentLoad(generation)) loading.value = false
  }
}

async function create(options: { omitAudit?: boolean } = {}) {
  if (creating.value || disposed.value) return
  creating.value = true
  error.value = ''
  message.value = ''
  invalidateLoads()
  try {
    const tripId = String(route.params.tripId)
    const versions = await listTripVersions(tripId)
    if (disposed.value) return
    const current = versions.find(item => item.is_current)
    if (!current) throw new Error('无法确认当前行程版本，请刷新后重试')

    // Only a brand-new flow may inherit the optional audit context. Recovery
    // from a historical run always targets the current trip version without
    // reusing its possibly stale audit identity.
    const hasExistingRun = Boolean(run.value || route.query.run)
    const routeAudit = typeof route.query.audit === 'string' ? route.query.audit : undefined
    const auditRunId = !options.omitAudit && !hasExistingRun ? routeAudit : undefined
    const result = await createTicketRun(
      tripId, current.trip_version_id, createIdempotencyKey('ticket-run'), auditRunId,
    )
    if (disposed.value) return
    if (!result.run_id) throw new Error('票务研究未返回任务编号，请刷新后查看当前行程')
    run.value = undefined
    runNotFound.value = false
    message.value = '已按当前行程版本启动票务研究。'
    await router.replace({ query: { run: result.run_id } })
    await load(result.run_id)
  } catch (cause) {
    if (!disposed.value) error.value = ticketErrorMessage(cause, '创建票务研究失败，请稍后重试。')
  } finally {
    if (!disposed.value) creating.value = false
  }
}

async function updateReadiness() {
  if (readinessBusy.value || !run.value) return
  readinessBusy.value = true
  error.value = ''
  try {
    const tripId = String(route.params.tripId)
    const versions = await listTripVersions(tripId)
    const current = versions.find(item => item.is_current)
    if (!current) throw new Error('无法确认当前行程版本，请刷新后重试')
    const result = await createReadinessRun(
      tripId, current.trip_version_id, createIdempotencyKey('ticket-readiness'),
    )
    await router.push(`/trips/${encodeURIComponent(tripId)}/readiness?run=${encodeURIComponent(result.run_id)}`)
  } catch (cause) {
    error.value = ticketErrorMessage(cause, '更新出行准备失败，请稍后重试。')
  } finally {
    readinessBusy.value = false
  }
}

async function resolve(issueId: string) {
  error.value = ''
  try {
    await resolveTicketIssue(issueId, 'resolved', undefined, createIdempotencyKey('ticket-issue'))
    await load()
  } catch (cause) {
    error.value = ticketErrorMessage(cause, '问题核查状态更新失败，请重试。')
  }
}

async function submitEvidence(item: TicketItem) {
  error.value = ''
  try {
    const form = forms[item.id]
    const result = await addTicketEvidence(item.id, {
      text: form.text,
      source_url: form.source_url || undefined,
      selected_target: item.target_label,
    }, createIdempotencyKey('ticket-evidence'))
    if (disposed.value) return
    message.value = '证据已保存，正在重新研究'
    if (result.rerun_id) {
      invalidateLoads()
      run.value = undefined
      runNotFound.value = false
      stopPolling()
      await router.replace({ query: { run: result.rerun_id } })
      await load(result.rerun_id)
    }
  } catch (cause) {
    error.value = ticketErrorMessage(cause, '提交证据失败，请重试。')
  }
}

onMounted(() => { void load() })
onBeforeUnmount(() => {
  disposed.value = true
  invalidateLoads()
})
</script>
<style scoped>.ticket-page{max-width:760px;margin:0 auto;padding:16px}.ticket-card,.issue-card{margin:12px 0}.issue-card{display:flex;justify-content:space-between;align-items:center}.evidence{margin-top:12px}.evidence-form{display:grid;gap:8px;margin-top:12px}.ticket-page :deep(.ant-btn){min-height:44px}@media(max-width:480px){.ticket-page{padding:8px 4px}.ticket-card{margin:8px 0}}</style>
