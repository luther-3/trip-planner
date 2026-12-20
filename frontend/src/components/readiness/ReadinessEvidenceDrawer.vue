<template><a-collapse v-if="evidence.length" class="evidence"><a-collapse-panel key="e" header="证据摘要"><div v-for="item in evidence" :key="item.source_ref"><strong>{{ item.title || item.source_kind }}</strong><span> · {{ item.captured_at }}</span><span v-if="item.is_expired"> · 已过期</span></div></a-collapse-panel></a-collapse></template>
<script setup lang="ts">
type Evidence = { source_ref: string; source_kind: string; title?: string; captured_at: string; is_expired?: boolean }
defineProps<{ evidence: Evidence[] }>()
</script>
