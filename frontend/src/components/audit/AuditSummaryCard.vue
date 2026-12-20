<template>
  <a-card title="行程核查" size="small">
    <div v-if="audit">状态：{{ audit.status }}；风险 {{ audit.summary?.warning || 0 }}，未知 {{ audit.summary?.unknown || 0 }}</div>
    <div v-else>尚未发起核查</div>
    <a-button v-if="audit" type="link" @click="$router.push(`/trips/${audit.trip_id}/audits/${audit.id}`)">查看详情</a-button>
  </a-card>
</template>
<script setup lang="ts">
import type { AuditRun } from '@/types/audit'
defineProps<{ audit?: AuditRun | null }>()
</script>
