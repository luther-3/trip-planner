<template><main class="recycle-page"><router-link to="/knowledge">← 返回收件箱</router-link><h1>回收站</h1><p>条目到期后会永久清理；在此之前可以恢复。</p><a-empty v-if="!items.length" description="回收站为空"/><a-card v-for="item in items" :key="item.id" class="recycle-card"><div><strong>{{ item.city_hint||'未指定城市' }}</strong><p>清理时间：{{ item.purge_after?new Date(item.purge_after).toLocaleString():'未知' }}</p></div><a-button type="primary" @click="restore(item.id)">恢复</a-button></a-card></main></template>
<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { message } from 'ant-design-vue'
import { listKnowledge, restoreKnowledgeItem, type KnowledgeItemSummary } from '@/services/api'

const items = ref<KnowledgeItemSummary[]>([])
async function load() {
  items.value = (await listKnowledge({ status: 'recycled', page_size: 100 })).items
}
async function restore(id: string) {
  await restoreKnowledgeItem(id)
  message.success('资料已恢复')
  await load()
}
onMounted(() => void load())
</script>
<style scoped>.recycle-page{max-width:800px;margin:auto}.recycle-page h1{margin:12px 0}.recycle-card{margin:12px 0}:deep(.ant-card-body){display:flex;justify-content:space-between;align-items:center;gap:16px}.recycle-card p{margin:6px 0;color:#64748b}</style>
