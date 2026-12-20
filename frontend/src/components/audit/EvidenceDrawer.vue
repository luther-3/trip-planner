<template><a-card v-if="evidence" size="small" title="证据"><pre>{{ JSON.stringify(evidence, null, 2) }}</pre></a-card></template>
<script setup lang="ts">
defineProps<{ evidence?: unknown }>()
</script>
<style scoped>pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>
