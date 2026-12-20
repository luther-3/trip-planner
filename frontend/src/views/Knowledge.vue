<template>
  <main class="knowledge-page">
    <header class="page-heading">
      <div><h1>知识收件箱</h1><p>粘贴可信资料或上传连续截图，原文会永久保留。</p></div>
      <div class="heading-actions"><router-link to="/knowledge/reviews">待审核</router-link><router-link to="/knowledge/recycle-bin">回收站</router-link></div>
    </header>
    <a-card class="entry-card">
      <a-tabs v-model:activeKey="mode">
        <a-tab-pane key="text" tab="粘贴文本">
          <a-form layout="vertical">
            <a-form-item label="攻略原文" required><a-textarea v-model:value="textForm.text" :rows="8" :maxlength="200000" show-count placeholder="直接粘贴你认为可信的攻略、推荐或帖子内容" /></a-form-item>
            <MetaFields v-model:source-url="textForm.source_url" v-model:city-hint="textForm.city_hint" v-model:user-note="textForm.user_note" />
            <a-button type="primary" html-type="button" size="large" block :loading="submitting" @click="submitText">保存并开始处理</a-button>
          </a-form>
        </a-tab-pane>
        <a-tab-pane key="images" tab="上传截图">
          <a-alert type="info" show-icon message="最多 4 张 JPEG/PNG/WebP；浏览器会把长边缩至约 2500px。服务端截图入口需先配置 OCR 后启用。" />
          <input ref="fileInput" class="file-input" type="file" accept="image/jpeg,image/png,image/webp" multiple @change="selectFiles" />
          <button class="file-picker" type="button" @click="fileInput?.click()">选择 1–4 张截图</button>
          <div v-if="selected.length" class="file-list"><div v-for="file in selected" :key="file.name + file.size"><span>{{ file.name }}</span><span>{{ formatBytes(file.size) }}</span></div></div>
          <a-form layout="vertical"><MetaFields v-model:source-url="imageForm.source_url" v-model:city-hint="imageForm.city_hint" v-model:user-note="imageForm.user_note" /><a-button type="primary" html-type="button" size="large" block :loading="submitting" :disabled="!selected.length" @click="submitImages">压缩、保存并开始处理</a-button></a-form>
        </a-tab-pane>
      </a-tabs>
    </a-card>
    <section class="list-section"><h2>最近资料</h2><a-spin :spinning="loading"><a-empty v-if="!items.length" description="还没有资料" /><div class="item-grid"><router-link v-for="item in items" :key="item.id" :to="`/knowledge/${item.id}`" class="item-card"><div><a-tag :color="statusColor[item.status]">{{ statusLabel[item.status] }}</a-tag><span>{{ item.input_type === 'text' ? '文本' : '截图' }}</span></div><strong>{{ item.city_hint || '未指定城市' }}</strong><time>{{ new Date(item.created_at).toLocaleString() }}</time></router-link></div></a-spin></section>
  </main>
</template>

<script setup lang="ts">
import { defineComponent, h, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import { createImageKnowledge, createTextKnowledge, listKnowledge, type KnowledgeItemSummary, type KnowledgeStatus } from '@/services/api'

const MetaFields = defineComponent({
  props: { sourceUrl: String, cityHint: String, userNote: String },
  emits: ['update:sourceUrl', 'update:cityHint', 'update:userNote'],
  setup(props, { emit }) { return () => h('div', { class: 'meta-grid' }, [
    h('label', ['来源链接（可选）', h('input', { value: props.sourceUrl, type: 'url', placeholder: 'https://…', onInput: (e: Event) => emit('update:sourceUrl', (e.target as HTMLInputElement).value) })]),
    h('label', ['城市提示（可选）', h('input', { value: props.cityHint, placeholder: '例如：杭州', onInput: (e: Event) => emit('update:cityHint', (e.target as HTMLInputElement).value) })]),
    h('label', { class: 'wide' }, ['个人备注（可选）', h('input', { value: props.userNote, placeholder: '为什么信任这条资料', onInput: (e: Event) => emit('update:userNote', (e.target as HTMLInputElement).value) })])
  ]) }
})

const router = useRouter(), mode = ref('text'), submitting = ref(false), loading = ref(false)
const fileInput = ref<HTMLInputElement>(), selected = ref<File[]>([]), items = ref<KnowledgeItemSummary[]>([])
const textForm = reactive({ text: '', source_url: '', city_hint: '', user_note: '' })
const imageForm = reactive({ source_url: '', city_hint: '', user_note: '' })
const statusLabel: Record<KnowledgeStatus, string> = { received: '已接收', processing: '处理中', review_required: '待审核', published: '已发布', failed: '失败', recycled: '回收站' }
const statusColor: Record<KnowledgeStatus, string> = { received: 'blue', processing: 'processing', review_required: 'orange', published: 'green', failed: 'red', recycled: 'default' }

async function refresh() { loading.value = true; try { items.value = (await listKnowledge({ page_size: 20 })).items } finally { loading.value = false } }
function formatBytes(value: number) { return value < 1024 * 1024 ? `${Math.ceil(value / 1024)} KB` : `${(value / 1024 / 1024).toFixed(1)} MB` }
function selectFiles(event: Event) { const files = [...((event.target as HTMLInputElement).files || [])]; if (files.length > 4) { message.error('一次最多选择 4 张截图'); selected.value = [] } else selected.value = files }
async function compress(file: File): Promise<Blob> { const bitmap = await createImageBitmap(file); const scale = Math.min(1, 2500 / Math.max(bitmap.width, bitmap.height)); if (scale === 1) { bitmap.close(); return file } const canvas = document.createElement('canvas'); canvas.width = Math.round(bitmap.width * scale); canvas.height = Math.round(bitmap.height * scale); canvas.getContext('2d')!.drawImage(bitmap, 0, 0, canvas.width, canvas.height); bitmap.close(); return await new Promise((resolve, reject) => canvas.toBlob(blob => blob ? resolve(blob) : reject(new Error('图片压缩失败')), file.type === 'image/png' ? 'image/png' : 'image/jpeg', .9)) }
async function submitText() { if (!textForm.text.trim()) return message.error('请先粘贴资料原文'); submitting.value = true; try { const created = await createTextKnowledge({ text: textForm.text, ...(textForm.source_url && { source_url: textForm.source_url }), ...(textForm.city_hint && { city_hint: textForm.city_hint }), ...(textForm.user_note && { user_note: textForm.user_note }) }); if (created.duplicate) message.info('检测到重复内容，仍已作为独立资料保存'); await router.push(`/knowledge/${created.item_id}`) } catch (e) { message.error((e as Error).message) } finally { submitting.value = false } }
async function submitImages() { submitting.value = true; try { const form = new FormData(); for (const file of selected.value) form.append('files', await compress(file), file.name); Object.entries(imageForm).forEach(([key, value]) => value && form.append(key, value)); const created = await createImageKnowledge(form); await router.push(`/knowledge/${created.item_id}`) } catch (e) { message.error((e as Error).message) } finally { submitting.value = false } }
onMounted(refresh)
</script>

<style scoped>
.knowledge-page{max-width:1100px;margin:auto}.page-heading{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;margin:16px 0 24px}.page-heading h1{margin:0;font-size:32px}.page-heading p{color:#64748b}.heading-actions{display:flex;gap:16px}.entry-card{border-radius:18px}.file-input{display:none}.file-picker{width:100%;min-height:100px;margin:16px 0;border:2px dashed #91caff;border-radius:14px;background:#f0f7ff;color:#1677ff;font-weight:600}.file-list{display:grid;gap:8px;margin-bottom:16px}.file-list div{display:flex;justify-content:space-between;background:#f6f8fa;padding:10px;border-radius:8px}.list-section{margin-top:28px}.item-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px}.item-card{display:grid;gap:10px;padding:16px;border:1px solid #e2e8f0;border-radius:12px;background:white;color:#334155}.item-card>div{display:flex;justify-content:space-between}.item-card time{font-size:12px;color:#94a3b8}:deep(.meta-grid){display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:18px}:deep(.meta-grid label){display:grid;gap:6px;color:#475569}:deep(.meta-grid input){min-height:42px;border:1px solid #d9d9d9;border-radius:6px;padding:8px 11px}:deep(.meta-grid .wide){grid-column:1/-1}@media(max-width:600px){.page-heading{align-items:flex-start;flex-direction:column}.page-heading h1{font-size:26px}:deep(.meta-grid){grid-template-columns:1fr}:deep(.meta-grid .wide){grid-column:auto}}
</style>
