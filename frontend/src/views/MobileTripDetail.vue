<template>
  <main class="mobile-detail" data-testid="offline-trip-detail">
    <header class="detail-header">
      <router-link class="back-link" to="/mobile" aria-label="返回离线行程列表">‹ 返回离线行程</router-link>
      <p class="eyebrow">本机离线快照</p>
      <h1>{{ payload ? `${payload.plan.city}行程` : '离线行程' }}</h1>
      <p v-if="payload" class="detail-dates">{{ formatDateRange(payload.plan.start_date, payload.plan.end_date) }}</p>
      <p v-if="payload && record" class="saved-at">
        电脑版本 {{ payload.version_no }} · 本机保存于 {{ formatDateTime(record.saved_at) }}
      </p>
      <p v-if="payload" class="offline-caption">以下内容来自已校验的本机快照；不会连接电脑或自动刷新。</p>
    </header>

    <section v-if="loading" class="detail-card state-card" aria-live="polite">正在读取本机离线快照…</section>
    <section v-else-if="loadMessage" class="detail-card state-card" role="alert" data-testid="offline-load-state">
      <strong>暂时无法打开这份离线行程</strong>
      <p>{{ loadMessage }}</p>
      <router-link class="secondary-link" to="/mobile">返回离线行程列表</router-link>
    </section>

    <template v-if="payload">
      <section v-if="payload.plan.weather_info?.length" class="detail-card" aria-labelledby="weather-title">
        <div class="section-title-row">
          <div>
            <p class="eyebrow">行程天气参考</p>
            <h2 id="weather-title">天气</h2>
          </div>
          <span class="quiet-tag">下载时保存</span>
        </div>
        <div class="weather-list">
          <article v-for="weather in payload.plan.weather_info" :key="weather.date" class="weather-item">
            <strong>{{ formatTripDate(weather.date) }}</strong>
            <span>{{ knownText(weather.day_weather) }} / {{ knownText(weather.night_weather) }}</span>
            <small>白天 {{ temperature(weather.day_temp) }} · 夜间 {{ temperature(weather.night_temp) }}</small>
            <small v-if="weather.wind_direction || weather.wind_power">{{ knownText(weather.wind_direction) }} {{ knownText(weather.wind_power) }}</small>
          </article>
        </div>
        <p class="freshness-note">天气是下载时保存的参考，不代表实时预报。</p>
      </section>

      <section
        v-for="day in payload.plan.days"
        :key="`${day.day_index}-${day.date}`"
        class="detail-card day-card"
        :aria-labelledby="`day-${day.day_index}-title`"
        data-testid="offline-day"
      >
        <div class="day-heading">
          <div>
            <p class="eyebrow">第 {{ day.day_index + 1 }} 天</p>
            <h2 :id="`day-${day.day_index}-title`">{{ formatTripDate(day.date) }}</h2>
          </div>
          <span class="day-mark" aria-hidden="true">{{ String(day.day_index + 1).padStart(2, '0') }}</span>
        </div>
        <p v-if="day.description" class="day-description">{{ day.description }}</p>
        <dl class="day-facts">
          <div>
            <dt>交通</dt>
            <dd>{{ knownText(day.transportation) }}</dd>
          </div>
          <div v-if="day.accommodation">
            <dt>住宿安排</dt>
            <dd>{{ day.accommodation }}</dd>
          </div>
        </dl>

        <section v-if="day.hotel" class="subsection" data-testid="offline-hotel">
          <div class="subsection-heading">
            <span class="subsection-icon" aria-hidden="true">宿</span>
            <div>
              <p class="eyebrow">住宿</p>
              <h3>{{ day.hotel.name }}</h3>
            </div>
          </div>
          <p v-if="day.hotel.address" class="detail-line">{{ day.hotel.address }}</p>
          <p v-if="day.hotel.type" class="detail-line">{{ day.hotel.type }}</p>
          <p v-if="hotelSelectionForPlan" class="provenance-note">
            电脑端记录为用户选定：{{ hotelSelectionForPlan.name }}。该来源来自已下载的行程版本链；不是本机新核验。
          </p>
          <p v-else class="provenance-note">快照未包含可核对的最终酒店选择来源；以上住宿文字来自行程版本。</p>
        </section>

        <section class="subsection" :aria-labelledby="`attractions-title-${day.day_index}`" :data-testid="`attractions-day-${day.day_index}`">
          <div class="subsection-heading">
            <span class="subsection-icon" aria-hidden="true">游</span>
            <div>
              <p class="eyebrow">当天安排</p>
              <h3 :id="`attractions-title-${day.day_index}`">景点</h3>
            </div>
          </div>
          <ol v-if="day.attractions.length" class="attraction-list">
            <li v-for="(attraction, index) in day.attractions" :key="`${attraction.name}-${index}`" class="attraction-item" data-testid="offline-attraction">
              <span class="sequence-number">{{ index + 1 }}</span>
              <div class="attraction-copy">
                <h4>{{ attraction.name }}</h4>
                <p v-if="attraction.address">{{ attraction.address }}</p>
                <p v-if="attraction.description">{{ attraction.description }}</p>
                <small v-if="attraction.visit_duration">建议游览 {{ attraction.visit_duration }} 分钟</small>
              </div>
            </li>
          </ol>
          <p v-else class="empty-detail">本日没有保存景点安排。</p>
        </section>

        <section class="subsection meals-subsection" :aria-labelledby="`meals-title-${day.day_index}`" :data-testid="`meals-day-${day.day_index}`">
          <div class="subsection-heading">
            <span class="subsection-icon" aria-hidden="true">食</span>
            <div>
              <p class="eyebrow">餐食参考</p>
              <h3 :id="`meals-title-${day.day_index}`">吃饭安排</h3>
            </div>
          </div>
          <div v-if="day.meals.length" class="meal-list">
            <article v-for="(meal, index) in day.meals" :key="`${meal.type}-${meal.name}-${index}`" class="meal-item" data-testid="offline-meal">
              <span class="meal-kind">{{ mealTypeLabel(meal.type) }}</span>
              <div>
                <strong>{{ meal.name }}</strong>
                <p v-if="meal.address">{{ meal.address }}</p>
                <p v-if="meal.description">{{ meal.description }}</p>
              </div>
            </article>
          </div>
          <p v-else class="empty-detail">本日没有保存餐食候选。</p>
          <p v-if="!day.meals.some(meal => meal.type === 'breakfast')" class="breakfast-note">早餐暂无安排，请按实际住宿与出发时间自行确认。</p>
          <p v-else class="breakfast-note">早餐提示来自行程快照；酒店早餐服务与营业安排未在本机实时核验。</p>
        </section>
      </section>

      <section class="detail-card checklist-card" aria-labelledby="readiness-title" data-testid="readiness-section">
        <div class="section-title-row">
          <div>
            <p class="eyebrow">版本关联的准备事项</p>
            <h2 id="readiness-title">出发前准备</h2>
          </div>
          <span class="state-pill" :class="`state-${payload.readiness.state}`">{{ checklistStateLabel(payload.readiness.state) }}</span>
        </div>
        <p class="freshness-note">仅显示本行程版本对应的电脑端记录；这是下载时的只读状态，不会在手机勾选或修改。</p>
        <p v-if="payload.readiness.captured_at" class="captured-line">资料记录时间：{{ formatDateTime(payload.readiness.captured_at) }}</p>
        <div v-if="payload.readiness.items.length" class="checklist-list">
          <article v-for="item in payload.readiness.items" :key="item.id" class="checklist-item">
            <div class="checklist-item-heading">
              <div>
                <h3>{{ item.title }}</h3>
                <p>{{ item.target_label }} · {{ progressLabel(item.progress) }}</p>
              </div>
              <span class="severity-tag">{{ severityLabel(item.severity) }}</span>
            </div>
            <p>{{ item.description }}</p>
            <ul v-if="item.materials.length" class="materials-list">
              <li v-for="material in item.materials" :key="material">{{ material }}</li>
            </ul>
            <p v-if="item.user_note" class="user-note">备注：{{ item.user_note }}</p>
            <dl class="time-facts">
              <div v-if="item.official_open_at"><dt>官方开放时间</dt><dd>{{ formatDateTime(item.official_open_at) }}</dd></div>
              <div v-if="item.official_deadline"><dt>官方截止时间</dt><dd>{{ formatDateTime(item.official_deadline) }}</dd></div>
              <div v-else-if="item.suggested_check_at"><dt>建议检查时间（非官方截止）</dt><dd>{{ formatDateTime(item.suggested_check_at) }}</dd></div>
              <div v-if="item.user_due_at"><dt>个人提醒时间</dt><dd>{{ formatDateTime(item.user_due_at) }}</dd></div>
            </dl>
            <p v-if="item.evidence.length" class="evidence-caption">来源证据</p>
            <ul v-if="item.evidence.length" class="evidence-list">
              <li v-for="(evidence, index) in item.evidence" :key="`${evidence.title}-${index}`">
                <strong>{{ evidence.title || authorityLabel(evidence.authority) }}</strong>
                <p v-if="evidence.excerpt">{{ evidence.excerpt }}</p>
                <small>记录于 {{ formatDateTime(evidence.captured_at) }} · {{ validityLabel(evidence.valid_until) }}</small>
              </li>
            </ul>
            <a v-if="safeHttpUrl(item.trusted_url)" class="source-link" :href="safeHttpUrl(item.trusted_url)!" target="_blank" rel="noopener noreferrer">
              手动打开准备来源
            </a>
            <p v-else-if="!item.evidence.length" class="unknown-note">没有来源证据或有效期，无法判断当前是否仍适用。</p>
          </article>
        </div>
        <p v-else class="section-empty">{{ checklistEmptyLabel(payload.readiness.state, '准备事项') }}</p>
      </section>

      <section class="detail-card checklist-card" aria-labelledby="tickets-title" data-testid="ticket-section">
        <div class="section-title-row">
          <div>
            <p class="eyebrow">版本关联的预约与票务</p>
            <h2 id="tickets-title">门票与预约</h2>
          </div>
          <span class="state-pill" :class="`state-${payload.tickets.state}`">{{ checklistStateLabel(payload.tickets.state) }}</span>
        </div>
        <p class="freshness-note">状态来自电脑端该行程版本的保存资料；不代表实时库存、价格或仍可预约。</p>
        <p v-if="payload.tickets.captured_at" class="captured-line">资料记录时间：{{ formatDateTime(payload.tickets.captured_at) }}</p>
        <div v-if="payload.tickets.items.length" class="checklist-list">
          <article v-for="item in payload.tickets.items" :key="item.id" class="checklist-item">
            <div class="checklist-item-heading">
              <div>
                <h3>{{ item.target_label }}</h3>
                <p>{{ formatTripDate(item.visit_date) }} · {{ ticketStatusLabel(item.status) }}</p>
              </div>
              <span class="severity-tag">{{ ticketRequirementLabel(item.requirement) }}</span>
            </div>
            <p>{{ item.rule_text || releaseRuleSummary(item.release_rule) }}</p>
            <p v-if="item.ticket_price_text">票价记录：{{ item.ticket_price_text }}（非实时）</p>
            <ul v-if="item.materials.length" class="materials-list">
              <li v-for="material in item.materials" :key="material">{{ material }}</li>
            </ul>
            <dl class="time-facts">
              <div v-if="item.official_open_at"><dt>官方开售时间</dt><dd>{{ formatDateTime(item.official_open_at) }}</dd></div>
              <div v-if="item.official_deadline"><dt>官方截止时间</dt><dd>{{ formatDateTime(item.official_deadline) }}</dd></div>
              <div v-else-if="item.suggested_check_at"><dt>建议检查时间（非官方截止）</dt><dd>{{ formatDateTime(item.suggested_check_at) }}</dd></div>
              <div><dt>实名要求</dt><dd>{{ realNameLabel(item.real_name_status) }}</dd></div>
            </dl>
            <p class="unknown-note">{{ validityLabel(item.valid_until) }}</p>
            <ul v-if="item.evidence.length" class="evidence-list">
              <li v-for="(evidence, index) in item.evidence" :key="`${evidence.title}-${index}`">
                <strong>{{ evidence.title || authorityLabel(evidence.authority) }}</strong>
                <p v-if="evidence.excerpt">{{ evidence.excerpt }}</p>
                <small>记录于 {{ formatDateTime(evidence.captured_at) }} · {{ evidence.is_stale ? '来源已标记过期' : validityLabel(evidence.valid_until) }}</small>
              </li>
            </ul>
            <a v-if="safeHttpUrl(item.official_url)" class="source-link" :href="safeHttpUrl(item.official_url)!" target="_blank" rel="noopener noreferrer">
              手动打开官方票务来源
            </a>
            <p v-else class="unknown-note">没有可手动打开的安全来源链接。</p>
          </article>
        </div>
        <p v-else class="section-empty">{{ checklistEmptyLabel(payload.tickets.state, '票务或预约资料') }}</p>
      </section>

      <section class="detail-card suggestions-card" aria-labelledby="suggestions-title">
        <p class="eyebrow">旅行提示</p>
        <h2 id="suggestions-title">整体建议</h2>
        <p>{{ payload.plan.overall_suggestions || '没有附加建议。' }}</p>
      </section>
      <PersonalNotebook :snapshot="payload" :service="notebookService" />
    </template>
  </main>
</template>

<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { createSnapshotStore } from '@/mobile/snapshot-store'
import { notebookService } from '@/mobile/notebook-service'
import PersonalNotebook from '@/components/mobile/PersonalNotebook.vue'
import type { ChecklistState, SnapshotPayload, SnapshotReleaseRule, StoredSnapshotRecord } from '@/mobile/snapshot-types'

const route = useRoute()
const loading = ref(true)
const loadMessage = ref('')
const payload = ref<SnapshotPayload | null>(null)
const record = ref<StoredSnapshotRecord | null>(null)

const hotelSelectionForPlan = computed(() => {
  const selected = payload.value?.hotel_selection
  if (!selected || selected.status !== 'user_selected') return null
  return selected
})

watch(
  () => [route.params.serverId, route.params.tripId],
  async ([rawServerId, rawTripId], _previous, onCleanup) => {
    let isCurrentRead = true
    onCleanup(() => { isCurrentRead = false })
    loading.value = true
    loadMessage.value = ''
    payload.value = null
    record.value = null
    await nextTick()
    if (!isCurrentRead) return
    // The mobile list can be tall; RouterLink navigation otherwise preserves
    // its scroll position and lands in the middle of a newly opened itinerary.
    // Keep this reset local to the offline-detail route, not global router behavior.
    window.scrollTo(0, 0)
    const serverId = routeParam(rawServerId)
    const tripId = routeParam(rawTripId)
    try {
      const stored = await createSnapshotStore().readTrip(serverId, tripId)
      if (!isCurrentRead) return
      if (!stored.record || !stored.payload) {
        loadMessage.value = stored.invalid_count > 0
          ? '本机没有找到可通过校验的快照；损坏或不支持的单份资料不会影响其他行程。'
          : '这台设备上没有找到该电脑来源与行程对应的离线快照。'
      } else {
        record.value = stored.record
        payload.value = stored.payload
      }
    } catch {
      if (isCurrentRead) loadMessage.value = '本机离线存储暂时无法读取；快照没有被删除，请返回列表或稍后重试。'
    } finally {
      if (isCurrentRead) loading.value = false
    }
  },
  { immediate: true }
)

function routeParam(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function formatDateRange(start: string, end: string): string {
  return start === end ? formatTripDate(start) : `${formatTripDate(start)} – ${formatTripDate(end)}`
}

function formatTripDate(value: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  return match ? `${match[1]}年${Number(match[2])}月${Number(match[3])}日` : value
}

function formatDateTime(value: string | null | undefined): string {
  if (!value) return '未知'
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? date.toLocaleString() : '未知'
}

function knownText(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '' || value === 'unknown' || value === '未知') return '未知'
  return String(value)
}

function temperature(value: number | string): string {
  if (typeof value === 'string' && ['unknown', 'unavailable', '未知', '暂无', ''].includes(value.trim().toLowerCase())) return '未知'
  return `${value}°`
}

function mealTypeLabel(type: string): string {
  return ({ breakfast: '早餐', lunch: '午餐', dinner: '晚餐', snack: '小吃' } as Record<string, string>)[type] || '餐食'
}

function checklistStateLabel(state: ChecklistState): string {
  return ({
    disabled: '电脑未启用', absent: '无对应资料', pending: '下载时处理中',
    ready: '下载时已完成', partial: '下载时部分完成', stale: '资料已过期', failed: '下载时失败'
  } as Record<ChecklistState, string>)[state]
}

function checklistEmptyLabel(state: ChecklistState, category: string): string {
  if (state === 'disabled') return `电脑端未启用${category}。`
  if (state === 'absent') return `下载此行程版本时没有对应的${category}。`
  if (state === 'pending') return `下载时${category}仍在处理中，未完成条目没有混入快照。`
  if (state === 'failed') return `电脑端记录为失败；没有可用的${category}条目。`
  return `此版本没有保存${category}条目。`
}

function progressLabel(progress: string): string {
  return ({ pending: '待处理', completed: '已完成', dismissed: '已忽略', stale: '已过期' } as Record<string, string>)[progress] || '状态未知'
}

function severityLabel(severity: string): string {
  return ({ blocking: '重要', important: '提醒', info: '参考' } as Record<string, string>)[severity] || '参考'
}

function ticketStatusLabel(status: string): string {
  return ({ confirmed: '保存状态：已确认', unknown: '状态未知', conflict: '信息冲突', unavailable: '当前不可用' } as Record<string, string>)[status] || '状态未知'
}

function ticketRequirementLabel(requirement: string): string {
  return ({
    not_required: '无需购票', free_reservation: '免费预约', timed_reservation: '预约时段',
    paid_ticket: '需购票', on_site: '现场办理', unknown: '要求未知', conflict: '要求冲突'
  } as Record<string, string>)[requirement] || '要求未知'
}

function realNameLabel(status: string): string {
  return ({ required: '需要实名', not_required: '无需实名', unknown: '实名要求未知', conflict: '实名要求冲突' } as Record<string, string>)[status] || '实名要求未知'
}

function releaseRuleSummary(rule: SnapshotReleaseRule): string {
  if (rule.kind === 'fixed_datetime') {
    return rule.fixed_datetime
      ? `固定开售时间：${formatDateTime(rule.fixed_datetime)}（${rule.timezone}）。`
      : `固定开售时间未知（${rule.timezone}）。`
  }
  if (rule.kind === 'rolling_advance_days') {
    const advance = rule.advance_days === null ? '提前天数未知' : `游玩日前 ${rule.advance_days} 天`
    const dailyTime = rule.daily_time || '每日时间未知'
    return `${advance}每日 ${dailyTime} 开放（${rule.timezone}）。`
  }
  if (rule.kind === 'daily_time_unknown_date') {
    return `记录的每日开放时刻：${rule.daily_time || '未知'}；适用日期未知（${rule.timezone}）。`
  }
  if (rule.kind === 'none') return '没有记录到放票时间规则。'
  return `放票时间未知（${rule.timezone}）。`
}

function authorityLabel(authority: string): string {
  return ({ official: '官方来源', professional: '专业来源', user_confirmed: '用户确认', knowledge: '本地知识', user: '用户记录' } as Record<string, string>)[authority] || '来源记录'
}

function validityLabel(value: string | null): string {
  if (!value) return '未提供有效期，无法判断当前是否仍适用。'
  const timestamp = Date.parse(value)
  if (!Number.isFinite(timestamp)) return '有效期格式未知，无法判断当前是否仍适用。'
  if (timestamp <= Date.now()) return `资料已过期（记录有效至 ${formatDateTime(value)}）。`
  return `资料记录有效至 ${formatDateTime(value)}；这不是实时状态。`
}

function safeHttpUrl(value: string | null | undefined): string | null {
  if (!value) return null
  try {
    const url = new URL(value)
    if (!['http:', 'https:'].includes(url.protocol) || !url.hostname || url.username || url.password) return null
    return url.href
  } catch {
    return null
  }
}
</script>

<style scoped>
.mobile-detail { box-sizing: border-box; width: min(100%, 760px); min-height: 100vh; margin: 0 auto; padding: calc(16px + env(safe-area-inset-top)) 16px calc(32px + env(safe-area-inset-bottom)); }
.detail-header { padding: 2px 3px 15px; }
.back-link { display: inline-flex; align-items: center; min-height: 44px; margin-bottom: 14px; color: var(--journey-green-dark); font-size: 14px; font-weight: 650; text-decoration: none; }
.back-link:hover { text-decoration: underline; }
.eyebrow { margin: 0 0 5px; color: var(--journey-muted); font-size: 11px; letter-spacing: .12em; }
.detail-header h1 { margin: 0; color: var(--journey-ink); font: 700 28px/1.25 var(--journey-serif); }
.detail-dates { margin: 8px 0 0; color: #4e5a53; font-size: 14px; }
.saved-at, .offline-caption { margin: 6px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.6; }
.detail-card { margin-top: 13px; padding: 18px; border: 1px solid rgba(128, 111, 89, .18); border-radius: 18px; background: var(--journey-card); box-shadow: var(--journey-shadow); }
.state-card { color: #785537; line-height: 1.65; }
.state-card p { margin: 7px 0 14px; }
.secondary-link, .source-link { display: inline-flex; align-items: center; min-height: 42px; color: var(--journey-green-dark); font-weight: 650; }
.section-title-row, .day-heading, .checklist-item-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.section-title-row h2, .day-heading h2, .suggestions-card h2 { margin: 0; font: 700 20px/1.3 var(--journey-serif); }
.quiet-tag { flex: 0 0 auto; padding: 6px 9px; border-radius: 999px; color: #696e65; background: #f0ede5; font-size: 11px; }
.weather-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 190px), 1fr)); gap: 9px; margin-top: 14px; }
.weather-item { display: grid; gap: 5px; padding: 12px; border-radius: 13px; background: #f7f3ea; }
.weather-item strong { font-size: 14px; }
.weather-item span { color: #405047; font-size: 13px; }
.weather-item small { color: var(--journey-muted); font-size: 11px; line-height: 1.5; }
.freshness-note, .captured-line { margin: 10px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.6; }
.day-card { padding-top: 17px; }
.day-mark { display: grid; flex: 0 0 40px; place-items: center; width: 40px; height: 40px; border-radius: 13px; color: var(--journey-green-dark); background: #e8eee7; font: 700 15px/1 var(--journey-serif); }
.day-description { margin: 10px 0 0; color: #515a54; font-size: 13px; line-height: 1.65; }
.day-facts { display: grid; gap: 8px; margin: 13px 0 0; }
.day-facts div, .time-facts div { display: grid; grid-template-columns: minmax(90px, 120px) minmax(0, 1fr); gap: 8px; }
.day-facts dt, .time-facts dt { color: var(--journey-muted); font-size: 12px; }
.day-facts dd, .time-facts dd { margin: 0; color: #39463f; font-size: 12px; line-height: 1.55; overflow-wrap: anywhere; }
.subsection { margin-top: 19px; padding-top: 16px; border-top: 1px solid #eee8de; }
.subsection-heading { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
.subsection-heading h3 { margin: 0; font: 700 16px/1.35 var(--journey-serif); }
.subsection-icon { display: grid; flex: 0 0 34px; place-items: center; width: 34px; height: 34px; border-radius: 11px; color: var(--journey-green-dark); background: #edf1e9; font-weight: 700; }
.detail-line { margin: 5px 0 0; color: #515a54; font-size: 13px; line-height: 1.55; }
.provenance-note, .breakfast-note { margin: 9px 0 0; padding: 9px 11px; border-radius: 10px; color: #655b45; background: #f7f2e6; font-size: 11px; line-height: 1.6; }
.attraction-list { display: grid; gap: 10px; margin: 0; padding: 0; list-style: none; }
.attraction-item { display: flex; align-items: flex-start; gap: 10px; }
.sequence-number { display: grid; flex: 0 0 25px; place-items: center; width: 25px; height: 25px; border-radius: 50%; color: white; background: var(--journey-green); font-size: 11px; }
.attraction-copy { min-width: 0; }
.attraction-copy h4 { margin: 1px 0 4px; font-size: 14px; line-height: 1.45; }
.attraction-copy p { margin: 3px 0; color: #5c655f; font-size: 12px; line-height: 1.6; overflow-wrap: anywhere; }
.attraction-copy small { display: block; margin-top: 5px; color: var(--journey-muted); font-size: 11px; }
.meal-list { display: grid; gap: 9px; }
.meal-item { display: flex; align-items: flex-start; gap: 10px; padding: 10px; border-radius: 12px; background: #f8f5ee; }
.meal-kind { flex: 0 0 42px; color: var(--journey-green-dark); font-size: 12px; font-weight: 700; }
.meal-item strong { font-size: 13px; line-height: 1.5; }
.meal-item p { margin: 4px 0 0; color: #5c655f; font-size: 11px; line-height: 1.55; overflow-wrap: anywhere; }
.empty-detail, .section-empty { margin: 9px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.6; }
.state-pill { flex: 0 0 auto; padding: 6px 9px; border-radius: 999px; color: #5e655e; background: #efeee8; font-size: 11px; }
.state-ready { color: #285646; background: #eaf3ed; }
.state-partial, .state-pending, .state-stale { color: #725a2f; background: #f8f0dc; }
.state-failed { color: #8c4334; background: #fbede8; }
.checklist-list { display: grid; gap: 11px; margin-top: 14px; }
.checklist-item { padding: 13px; border: 1px solid #eee8de; border-radius: 14px; background: #fffefa; }
.checklist-item h3 { margin: 0; font: 700 15px/1.4 var(--journey-serif); }
.checklist-item-heading p { margin: 4px 0 0; color: var(--journey-muted); font-size: 11px; line-height: 1.5; }
.checklist-item > p { margin: 10px 0 0; color: #4d5952; font-size: 12px; line-height: 1.65; overflow-wrap: anywhere; }
.severity-tag { flex: 0 0 auto; color: #746247; font-size: 10px; }
.materials-list { display: flex; flex-wrap: wrap; gap: 6px; margin: 9px 0 0; padding: 0; list-style: none; }
.materials-list li { padding: 5px 8px; border-radius: 999px; color: #59635b; background: #f1eee7; font-size: 10px; }
.user-note { padding: 8px 10px; border-radius: 9px; background: #f6f1e8; }
.time-facts { display: grid; gap: 6px; margin: 11px 0 0; }
.evidence-caption { margin: 11px 0 0; color: #59635b; font-size: 11px; font-weight: 700; }
.evidence-list { display: grid; gap: 8px; margin: 7px 0 0; padding: 0; list-style: none; }
.evidence-list li { padding: 9px; border-radius: 10px; background: #f7f4ed; }
.evidence-list strong { font-size: 11px; }
.evidence-list p { margin: 4px 0; color: #59635b; font-size: 11px; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; }
.evidence-list small, .unknown-note { display: block; margin: 5px 0 0; color: var(--journey-muted); font-size: 10px; line-height: 1.6; }
.source-link { min-height: 42px; margin-top: 4px; font-size: 12px; }
.suggestions-card > p:last-child { margin: 9px 0 0; color: #4d5952; font-size: 13px; line-height: 1.75; white-space: pre-wrap; overflow-wrap: anywhere; }
@media (max-width: 420px) {
  .mobile-detail { padding-right: 11px; padding-left: 11px; }
  .detail-card { padding: 15px; }
  .day-facts div, .time-facts div { grid-template-columns: 92px minmax(0, 1fr); }
  .checklist-item-heading { align-items: flex-start; }
}
</style>
