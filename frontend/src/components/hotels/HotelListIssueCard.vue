<template>
  <article class="issue-card">
    <strong>{{ labels[issue.issue_kind] || '列表识别问题' }}</strong>
    <p>{{ reason }}</p>
    <template v-if="sourceIssue && issue.source_slice">
      <div class="source-meta">
        <span>来源图片：第 {{ issue.source_slice.asset_sequence + 1 }} 张</span>
        <span>切片：第 {{ issue.source_slice.slice_sequence + 1 }} 段</span>
        <span>纵向位置：y={{ issue.source_slice.y_start }}..{{ issue.source_slice.y_end }}</span>
        <span>尺寸：{{ issue.source_slice.pixel_width }}×{{ issue.source_slice.pixel_height }}</span>
      </div>
      <img v-if="previewVisible" class="source-preview" :src="previewUrl" alt="问题来源切片预览" @error="previewVisible = false">
      <p v-else class="preview-fallback">来源切片暂时无法预览，但仍可以补图或处理此问题。</p>
      <p v-if="issue.source_slice.candidate_names.length" class="candidate-names">已识别酒店：{{ issue.source_slice.candidate_names.join('、') }}</p>
      <p v-else class="candidate-names">该切片目前没有已保存的酒店名称。</p>
    </template>
    <template v-if="issue.issue_kind === 'property_match'">
      <select v-if="options.length" v-model="propertyId" aria-label="选择匹配物业">
        <option value="">请选择</option>
        <option v-for="item in options" :key="item.id" :value="item.id">{{ item.canonical_name }} {{ item.canonical_address || '' }}</option>
      </select>
      <button :disabled="!propertyId" @click="emit('resolve', issue.id, propertyId, false)">确认物业匹配</button>
      <button @click="emit('resolve', issue.id, undefined, true)">无法确认，排除此酒店候选</button>
    </template>
    <template v-else-if="sourceIssue">
      <label class="supplement-label">上传该区域的局部补图（可选）
        <input aria-label="问题补图" type="file" accept="image/jpeg,image/png,image/webp" @change="upload">
      </label>
      <button v-if="issue.issue_kind === 'truncated_card'" @click="emit('resolve', issue.id, undefined, true)">相邻切片已有完整卡，忽略此问题</button>
      <button @click="emit('resolve', issue.id, undefined, false)">{{ issue.issue_kind === 'tile_failed' ? '确认此切片问题已处理' : '确认补图或处理完成' }}</button>
    </template>
    <template v-else>
      <button @click="emit('resolve', issue.id, undefined, false)">标记为已处理</button>
    </template>
  </article>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { HotelListIssue } from '@/types/hotels'

const props = defineProps<{ batchId: string; issue: HotelListIssue }>()
const emit = defineEmits<{ supplement: [string, File]; resolve: [string, string | undefined, boolean] }>()
const propertyId = ref('')
const previewVisible = ref(true)
const labels: Record<string, string> = { tile_failed: '切片处理失败', truncated_card: '卡片被截断', low_quality: '识别质量不足', suspected_duplicate: '疑似重复酒店', property_match: '物业需要确认', context_conflict: '查询条件冲突' }
const details = computed(() => { try { return JSON.parse(props.issue.details_json || '{}') } catch { return {} } })
const options = computed(() => details.value.property_options || [])
const sourceIssue = computed(() => ['truncated_card', 'tile_failed'].includes(props.issue.issue_kind))
const previewUrl = computed(() => `/api/hotel-list-batches/${encodeURIComponent(props.batchId)}/slices/${encodeURIComponent(props.issue.source_slice?.slice_id || '')}/image`)
const reason = computed(() => props.issue.issue_kind === 'property_match' ? '请选择与列表酒店对应的高德物业。' : sourceIssue.value ? '请核对来源切片。若相邻切片已有完整卡片，可以直接忽略；否则上传局部补图。' : '请处理此列表识别问题。')
function upload(event: Event) { const file = (event.target as HTMLInputElement).files?.[0]; if (file) emit('supplement', props.issue.id, file) }
</script>

<style scoped>
.issue-card { min-width: 0; border: 1px solid #faad14; padding: 12px; border-radius: 10px; display: grid; gap: 8px; overflow: hidden }
.source-meta { display: flex; flex-wrap: wrap; gap: 6px 12px; color: #555; font-size: 13px }
.source-preview { display: block; width: 100%; max-width: 100%; height: auto; max-height: 420px; object-fit: contain; object-position: top; border: 1px solid #ddd; border-radius: 6px }
.preview-fallback, .candidate-names { margin: 0; color: #666; overflow-wrap: anywhere }
.supplement-label { display: grid; gap: 4px }
button, input, select { min-height: 44px; max-width: 100% }
</style>
