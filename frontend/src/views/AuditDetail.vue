<template>
  <main class="audit-page">
    <a-page-header title="行程核查详情" @back="$router.back()" />
    <a-alert v-if="error" type="error" :message="error" />
    <a-spin v-else-if="!audit" />
    <template v-else>
      <a-alert :type="audit.status === 'partial' ? 'warning' : 'info'" :message="`核查状态：${audit.status}`" description="当前结果是估算而非精确排程。" />
      <a-button v-if="audit.status === 'completed' || audit.status === 'partial'" type="primary" @click="$router.push(`/trips/${route.params.tripId}/readiness?audit=${audit.id}`)">✅ 生成出行准备</a-button>
      <FindingCard v-for="finding in audit.findings" :key="finding.id" :finding="finding" />
    </template>
  </main>
</template>
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { getAudit } from '@/services/api'
import type { AuditDetail } from '@/types/audit'
import FindingCard from '@/components/audit/FindingCard.vue'
const route = useRoute(); const audit = ref<AuditDetail | null>(null); const error = ref(''); let timer: number | undefined
async function load(){ try { audit.value = await getAudit(String(route.params.auditId)); if (audit.value.status === 'queued' || audit.value.status === 'running') timer = window.setTimeout(load, 2000) } catch (e) { error.value = e instanceof Error ? e.message : '读取核查失败' } }
onMounted(load); onBeforeUnmount(() => { if (timer) window.clearTimeout(timer) })
</script>
<style scoped>.audit-page{max-width:900px;margin:0 auto;padding:16px}.finding{margin-top:12px}.audit-page :deep(.ant-card){overflow-wrap:anywhere}</style>
