<template>
  <main class="restaurant-page">
    <header class="restaurant-header">
      <button type="button" class="back-link" @click="router.back">← 返回行程</button>
      <p class="eyebrow">MEAL NOTES</p>
      <h1>餐厅建议</h1>
      <p>每餐保留少量可信候选，到附近再按排队、距离和心情选择。</p>
    </header>
    <a-alert v-if="error" type="error" :message="error" />
    <a-alert v-if="message" type="success" :message="message" />
    <a-button v-if="run && hasMealOptions && !showPreferences" class="preference-button" @click="showPreferences = true">调整饮食偏好</a-button>
    <RestaurantPreferencesForm v-if="!run || run.status==='failed' || showPreferences" @submit="create" />
    <a-spin v-if="loading" />
    <template v-if="run">
      <a-result v-if="run.status==='queued'||run.status==='running'" status="info" title="正在生成餐厅建议" />
      <a-alert v-if="hasMealOptions && run.status==='partial'" type="warning" show-icon message="部分餐次候选不足；已有内容仍可使用，营业、排队、价格和预约请临行确认。" />
      <a-button v-if="['ready','partial'].includes(run.status) && !hasMealOptions" class="readiness-button" type="primary" @click="updateReadiness">更新出行准备清单</a-button>
      <section v-if="mealGroups.length" class="meal-options-section">
        <h2>按餐次候选</h2>
        <a-card v-for="group in mealGroups" :key="group.key" class="meal-group" :title="`${group.dayLabel} · ${mealLabel(group.mealSegment)}`">
          <a-list :data-source="group.options" item-layout="vertical">
            <template #renderItem="{ item }">
              <a-list-item>
                <a-list-item-meta :title="item.display_name">
                  <template #description>
                    <a-space wrap>
                      <a-tag>{{ item.cuisine_type }}</a-tag>
                      <a-tag>{{ sourceLabel(item.source_kind) }}</a-tag>
                      <a-tag :color="verificationColor(item.verification_status)">{{ verificationLabel(item.verification_status) }}</a-tag>
                      <span v-if="item.area_label">{{ item.area_label }}</span>
                    </a-space>
                  </template>
                </a-list-item-meta>
                <p v-if="item.reason" class="option-reason">{{ item.reason }}</p>
                <p v-if="item.address" class="option-address">{{ item.address }}</p>
                <a-alert v-if="publicRisks(item.risks).length" type="warning" show-icon :message="publicRisks(item.risks).join('；')" />
              </a-list-item>
            </template>
          </a-list>
        </a-card>
      </section>
      <section v-if="run.breakfast_options?.length && hasMealOptions" class="breakfast-section">
        <h2>早餐提示</h2>
        <a-tag v-for="hint in run.breakfast_options" :key="`${hint.day_pointer}-${hint.display_name}`" class="breakfast-tag">{{ hint.day_pointer }} · {{ hint.display_name }}</a-tag>
      </section>
      <template v-if="!hasMealOptions">
        <section v-if="run.anchors?.length"><h2>餐厅锚点</h2><AnchorRestaurantCard v-for="anchor in run.anchors" :key="anchor.id" :anchor="anchor" :readonly="run.status === 'stale'" @choice="choice(anchor,$event)" /></section>
        <section v-if="run.areas?.length"><h2>灵活餐饮区域</h2><FlexibleDiningAreaCard v-for="area in run.areas" :key="area.id" :area="area" /></section>
        <RestaurantEvidenceDrawer :anchors="run.anchors || []" />
      </template>
      <a-empty v-if="!hasMealOptions && !run.anchors?.length && !run.areas?.length" description="当前没有可用餐厅候选；可稍后重试。" />
    </template>
  </main>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { createRestaurantRun, createReadinessRun, getCurrentRestaurants, listTripVersions, restaurantChoice } from '@/services/api'
import { createIdempotencyKey } from '@/utils/idempotency'
import type { RestaurantAnchor, RestaurantRun } from '@/types/restaurants'
import RestaurantPreferencesForm from '@/components/restaurants/RestaurantPreferencesForm.vue'
import AnchorRestaurantCard from '@/components/restaurants/AnchorRestaurantCard.vue'
import FlexibleDiningAreaCard from '@/components/restaurants/FlexibleDiningAreaCard.vue'
import RestaurantEvidenceDrawer from '@/components/restaurants/RestaurantEvidenceDrawer.vue'

const route = useRoute(); const router = useRouter(); const run = ref<RestaurantRun>(); const loading = ref(false); const error = ref(''); const message = ref('')
const showPreferences = ref(false)
let timer: number | undefined

const hasMealOptions = computed(() => !!run.value?.meal_options?.length)
const mealGroups = computed(() => {
  const grouped = new Map<string, { key: string; dayLabel: string; mealSegment: string; options: NonNullable<RestaurantRun['meal_options']> }>()
  for (const option of run.value?.meal_options || []) {
    const key = `${option.day_pointer}-${option.meal_segment}`
    const dayIndex = Number(option.day_pointer.replace('/days/', ''))
    const dayLabel = Number.isInteger(dayIndex) && dayIndex >= 0 ? `第${dayIndex + 1}天` : '当日'
    const group = grouped.get(key) || { key, dayLabel, mealSegment: option.meal_segment, options: [] }
    group.options.push(option)
    grouped.set(key, group)
  }
  return Array.from(grouped.values()).sort((left, right) => left.key.localeCompare(right.key))
})

function mealLabel(value: string) { return ({ lunch: '午餐', dinner: '晚餐', breakfast: '早餐' } as Record<string, string>)[value] || value }
function sourceLabel(value?: string) { return ({ local_knowledge: '本地知识', llm: '模型补充', amap: '高德附近餐饮', system_rule: '系统规则' } as Record<string, string>)[value || ''] || '待核查来源' }
function verificationLabel(value?: string) { return ({ exact_poi: '已找到具体 POI', brand_area: '品牌/区域', unverified: '待核查' } as Record<string, string>)[value || ''] || '待核查' }
function verificationColor(value?: string) { return value === 'exact_poi' ? 'green' : value === 'brand_area' ? 'orange' : 'default' }
function publicRisks(risks?: string[]) {
  const internalMarkers = ['本餐核验候选不足', '跨餐次复用', '同名全程最多', '为满足最低候选数', '保底类型']
  return (risks || []).filter(risk => !internalMarkers.some(marker => risk.includes(marker)))
}

async function load() {
  try {
    run.value = await getCurrentRestaurants(String(route.params.tripId))
    if (timer) window.clearTimeout(timer)
    if (run.value && ['queued', 'running'].includes(run.value.status)) timer = window.setTimeout(load, 1500)
  } catch (e: any) { if (e?.response?.status !== 404) error.value = e instanceof Error ? e.message : '读取失败' }
}

async function create(payload: Record<string, unknown>) {
  loading.value = true; error.value = ''; message.value = ''
  try { const versions = await listTripVersions(String(route.params.tripId)); const current = versions.find(item => item.is_current) || versions[0]; if (!current) throw new Error('当前行程版本不存在'); showPreferences.value = false; await createRestaurantRun(String(route.params.tripId), current.trip_version_id, payload, createIdempotencyKey('restaurant')); await load() }
  catch (e) { error.value = e instanceof Error ? e.message : '生成失败' } finally { loading.value = false }
}

async function updateReadiness() {
  loading.value = true; error.value = ''; message.value = ''
  try {
    const versions = await listTripVersions(String(route.params.tripId)); const current = versions.find(item => item.is_current) || versions[0]; if (!current) throw new Error('当前行程版本不存在')
    const created = await createReadinessRun(String(route.params.tripId), current.trip_version_id, createIdempotencyKey('restaurant-readiness'))
    message.value = `已按当前行程版本创建出行准备清单（${created.status}）`; await router.push(`/trips/${encodeURIComponent(String(route.params.tripId))}/readiness?run=${encodeURIComponent(created.run_id)}`)
  } catch (e) { error.value = e instanceof Error ? e.message : '更新出行准备失败' } finally { loading.value = false }
}

async function choice(anchor: RestaurantAnchor, event: string) {
  if (!['accept', 'dismiss', 'reopen'].includes(event)) return
  try { await restaurantChoice(anchor.id, event as 'accept' | 'dismiss' | 'reopen', createIdempotencyKey('restaurant-choice')); await load() }
  catch (e) { error.value = e instanceof Error ? e.message : '操作失败' }
}
onMounted(load); onBeforeUnmount(() => { if (timer) window.clearTimeout(timer) })
</script>

<style scoped>
.restaurant-page { width: min(1120px, 100%); margin: 0 auto; padding: 18px 6px 48px; }
.restaurant-header { max-width: 760px; margin-bottom: 26px; }
.back-link { min-height: 40px; padding: 0; border: 0; color: var(--journey-green-dark); background: transparent; cursor: pointer; }
.eyebrow { margin: 18px 0 7px; color: var(--journey-terracotta); font-size: 11px; font-weight: 750; letter-spacing: .18em; }
.restaurant-header h1 { margin: 0; color: var(--journey-ink); font: 700 clamp(34px, 4vw, 52px)/1.2 var(--journey-serif); }
.restaurant-header p:last-child { margin: 12px 0 0; color: var(--journey-muted); font-size: 15px; line-height: 1.8; }
.restaurant-card, .meal-group { margin: 0; border-radius: 16px; background: rgba(255,253,248,.88); box-shadow: none; }
.restaurant-page h2 { margin: 28px 0 14px; font: 700 24px/1.3 var(--journey-serif); color: var(--journey-ink); }
.meal-options-section { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.meal-options-section > h2 { grid-column: 1 / -1; margin-bottom: 0; }
.meal-group :deep(.ant-card-head) { border-bottom-color: rgba(128,111,89,.16); }
.meal-group :deep(.ant-card-head-title) { font-family: var(--journey-serif); font-size: 18px; }
.meal-group :deep(.ant-list-item) { padding: 16px 0; align-items: stretch; }
.meal-group :deep(.ant-list-item-meta-title) { color: var(--journey-ink); font-size: 16px; font-weight: 700; }
.meal-group :deep(.ant-tag) { border-radius: 999px; }
.readiness-button, .preference-button { min-height: 44px; margin: 8px 0 16px; border-radius: 10px; }
.option-reason, .option-address { margin: 5px 0; color: var(--journey-muted); line-height: 1.6; }
.breakfast-section { margin-top: 30px; padding: 20px; border: 1px solid rgba(128,111,89,.18); border-radius: 16px; background: rgba(255,253,248,.68); }
.breakfast-section h2 { margin-top: 0; }
.breakfast-tag { margin: 4px; padding: 6px 10px; border-radius: 999px; }
@media (max-width: 720px) {
  .restaurant-page { padding: 10px 2px 36px; }
  .restaurant-header { margin-bottom: 20px; }
  .meal-options-section { grid-template-columns: 1fr; gap: 12px; }
  .restaurant-page :deep(.ant-btn) { min-height: 44px; }
  .restaurant-page :deep(.ant-card-body) { padding: 14px; }
}
</style>
