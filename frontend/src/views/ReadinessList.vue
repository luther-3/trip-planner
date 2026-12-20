<template>
  <main class="readiness-page">
    <a-page-header title="✅ 出行准备" @back="router.back()" />
    <a-alert v-if="error" type="warning" :message="error" show-icon />
    <a-spin v-if="loading" />
    <template v-else-if="run">
      <a-alert v-if="run.status === 'stale'" type="info" message="基于旧行程版本，仅供历史查看" show-icon />
      <a-button v-if="run.status === 'queued' || run.status === 'running'" @click="cancel" :loading="cancelling">取消生成</a-button>
      <a-card v-for="action in run.actions" :key="action.id" class="action-card" :class="action.severity">
        <template #title><span>{{ action.progress === 'completed' ? '✅' : action.progress === 'dismissed' ? '🙈' : '⬜' }} {{ action.title }}</span></template>
        <a-tag>{{ labels[action.severity] }}</a-tag>
        <a-tag v-if="action.official_open_at">官方开始：{{ format(action.official_open_at) }}</a-tag>
        <a-tag v-if="action.official_deadline">官方截止：{{ format(action.official_deadline) }}</a-tag>
        <a-tag v-else-if="action.suggested_check_at">建议检查时间，不是官方截止：{{ format(action.suggested_check_at) }}</a-tag>
        <p>{{ action.description }}</p>
        <small v-if="action.trusted_domain">可信入口：{{ action.trusted_domain }}</small>
        <a :href="(action as any).trusted_url" target="_blank" rel="noopener noreferrer" v-if="(action as any).trusted_url" class="entry">打开可信入口</a>
        <ReadinessEvidenceDrawer :evidence="action.evidence" />
        <a-input v-if="run.is_current_trip_version" v-model:value="notes[action.id]" placeholder="添加备注" maxlength="2000" />
        <a-date-picker v-if="run.is_current_trip_version" v-model:value="dates[action.id]" show-time />
        <a-button v-if="run.is_current_trip_version" size="small" @click="saveOverride(action)">保存覆盖</a-button>
        <a-space v-if="run.is_current_trip_version && action.progress !== 'stale'" wrap>
          <a-button size="small" @click="update(action, 'complete')">完成</a-button>
          <a-button size="small" @click="update(action, 'dismiss')">忽略</a-button>
          <a-button size="small" @click="update(action, 'reopen')">重开</a-button>
        </a-space>
      </a-card>
      <a-card v-if="run.is_current_trip_version" title="新增个人事项"><ManualReadinessForm :run-id="run.id" @created="load" /></a-card>
      <a-empty v-if="!run.actions.length" description="暂无准备事项" />
    </template>
    <div v-else class="empty-state">
      <a-empty description="还没有准备清单" />
      <a-button type="primary" @click="generate">生成准备清单</a-button>
    </div>
  </main>
</template>
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { cancelReadinessRun, createReadinessRun, getCurrentReadiness, getReadinessRun, listTripVersions, readinessEvent, readinessOverride, type ReadinessAction, type ReadinessRun } from '@/services/api'
import ManualReadinessForm from '@/components/readiness/ManualReadinessForm.vue'; import ReadinessEvidenceDrawer from '@/components/readiness/ReadinessEvidenceDrawer.vue'
const route = useRoute(); const router = useRouter(); const loading = ref(true); const error = ref(''); const run = ref<ReadinessRun | null>(null); const cancelling = ref(false); const disposed = ref(false); let pollTimer: number | undefined
const labels = { blocking: '阻塞', important: '重要', info: '提示' }
const tripId = String(route.params.tripId); const notes = ref<Record<string,string>>({}); const dates = ref<Record<string, any>>({})
const key = () => `readiness-${Date.now()}-${Math.random().toString(36).slice(2)}`
const format = (value: string) => new Date(value).toLocaleString('zh-CN', { hour12: false })
async function load() { try { const current = await getCurrentReadiness(tripId); if (!disposed.value) run.value = current } catch (e) { if (!disposed.value) error.value = e instanceof Error ? e.message : '暂无准备清单' } finally { if (!disposed.value) loading.value = false } }
function sleep(ms: number) { return new Promise<void>(resolve => { pollTimer = window.setTimeout(resolve, ms) }) }
async function generate() {
  error.value = ''
  try {
    const versions = await listTripVersions(tripId)
    const current = versions.find(version => version.is_current)
    if (!current) throw new Error('无法确定当前行程版本，请刷新后重试')
    const auditId = typeof route.query.audit === 'string' ? route.query.audit : typeof route.query.audit_id === 'string' ? route.query.audit_id : undefined
    const created = await createReadinessRun(tripId, current.trip_version_id, key(), auditId)
    for (let attempt = 0; attempt < 30 && !disposed.value; attempt += 1) {
      const next = await getReadinessRun(created.run_id)
      if (disposed.value) return
      run.value = next
      if (!['queued', 'running'].includes(next.status)) break
      await sleep(1000)
    }
  } catch (e) { if (!disposed.value) error.value = e instanceof Error ? e.message : '生成失败' }
}
async function cancel() { if (!run.value) return; cancelling.value = true; try { await cancelReadinessRun(run.value.id); await load() } finally { cancelling.value = false } }
async function update(action: ReadinessAction, event: 'complete' | 'dismiss' | 'reopen') { await readinessEvent(action.id, event, key()); await load() }
async function saveOverride(action: ReadinessAction) { await readinessOverride(action.id, { user_note: notes.value[action.id], user_due_at: dates.value[action.id]?.toISOString?.() }, key()); await load() }
async function loadRequested(runId: string) {
  try {
    for (let attempt = 0; attempt < 30 && !disposed.value; attempt += 1) {
      const requested = await getReadinessRun(runId)
      if (requested.trip_id !== tripId) throw new Error('readiness run belongs to another trip')
      if (disposed.value) return
      run.value = requested
      if (!['queued', 'running'].includes(requested.status)) break
      await sleep(1000)
    }
  } catch (e) { if (!disposed.value) error.value = e instanceof Error ? e.message : 'unable to load readiness run' }
  finally { if (!disposed.value) loading.value = false }
}
onMounted(() => { const requested = typeof route.query.run === 'string' ? route.query.run : undefined; requested ? loadRequested(requested) : load() })
onBeforeUnmount(() => { disposed.value = true; if (pollTimer !== undefined) window.clearTimeout(pollTimer) })
</script>
<style scoped>
.readiness-page { max-width: 760px; margin: 0 auto; }
.action-card { margin: 12px 0; border-left: 4px solid #1677ff; }
.action-card.blocking { border-left-color: #cf1322; }
.action-card.important { border-left-color: #d48806; }
.action-card.info { border-left-color: #1677ff; }
@media (max-width: 480px) { .readiness-page { padding: 0 4px; } .action-card :deep(.ant-btn) { min-height: 44px; } }
</style>
