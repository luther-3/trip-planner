<template><main class="review-page"><header><div><router-link to="/knowledge">← 返回收件箱</router-link><h1>声明审核</h1><p>这里只显示硬事实、冲突、歧义或证据不足的声明。</p></div></header><a-empty v-if="!claims.length" description="没有待审核声明"/><a-card v-for="claim in claims" :key="claim.id" class="review-card"><h2>{{ claim.canonical_name }} <small>{{ claim.city }}</small></h2><p><b>{{ claim.predicate }}</b>：{{ value(claim.value_json) }}</p><blockquote>{{ claim.evidence_text }}</blockquote><a-alert type="warning" :message="claim.review_reason || '需要人工确认'"/><div class="actions"><a-button type="primary" @click="decide(claim.id,'accept')">接受</a-button><a-button danger @click="decide(claim.id,'reject')">拒绝</a-button><a-button @click="edit(claim)">编辑后接受</a-button></div></a-card></main></template>
<script setup lang="ts">
import { h, onMounted, ref } from 'vue'
import { message, Modal } from 'ant-design-vue'
import { decideKnowledgeClaim, listKnowledgeReviews, type KnowledgeClaim } from '@/services/api'

const claims = ref<KnowledgeClaim[]>([])
function value(raw: string) { try { return JSON.parse(raw) } catch { return raw } }
async function load() { claims.value = (await listKnowledgeReviews()).claims }
async function decide(id: string, decision: string, decided_value?: unknown) {
  await decideKnowledgeClaim(id, { decision, decided_value })
  message.success('审核决定已追加保存')
  await load()
}
function edit(claim: KnowledgeClaim) {
  let edited = String(value(claim.value_json))
  Modal.confirm({
    title: '编辑声明值',
    content: () => h('input', {
      value: edited,
      onInput: (event: Event) => { edited = (event.target as HTMLInputElement).value },
      style: 'width:100%;padding:8px'
    }),
    onOk: () => decide(claim.id, 'edit', edited)
  })
}
onMounted(() => void load())
</script>
<style scoped>.review-page{max-width:900px;margin:auto}.review-page header{margin:16px 0 24px}.review-page h1{margin:8px 0}.review-card{margin-bottom:14px;border-radius:14px}.review-card small{color:#64748b}.review-card blockquote{border-left:3px solid #faad14;background:#fffbe6;padding:10px 14px;margin:12px 0}.actions{display:flex;gap:10px;margin-top:16px;flex-wrap:wrap}.actions button{min-height:42px}</style>
