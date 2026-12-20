<template><a-drawer :open="open" title="酒店证据" placement="bottom" @close="$emit('close')"><slot><p>当前候选未返回可展开的证据正文，请以证据编号和来源状态为准。</p></slot></a-drawer></template>
<script setup lang="ts">
defineProps<{ open: boolean }>()
defineEmits<{ close: [] }>()
</script>
