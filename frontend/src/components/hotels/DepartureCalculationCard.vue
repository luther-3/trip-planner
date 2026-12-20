<template><article v-if="data" class="departure"><h3>离境时间计算</h3><p>终点：{{ data.terminal_name }}</p><p>出发时间：{{ data.departure_at }}</p><p>预留：{{ data.arrival_buffer_minutes }} 分钟</p><p v-if="data.route_status!=='completed'">路线暂不可计算；不会据此自动建议更换酒店。</p></article></template>
<script setup lang="ts">
defineProps<{ data?: Record<string, unknown> | null }>()
</script>
<style scoped>.departure{border-left:4px solid #faad14;background:#fffbe6;padding:14px;border-radius:8px}</style>
