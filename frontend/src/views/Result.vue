<template>
  <div class="result-container">
    <a-spin v-if="loadingTrip" tip="正在读取行程..." class="page-state" />
    <a-result v-else-if="loadError" status="warning" title="无法读取行程" :sub-title="loadError">
      <template #extra><a-button type="primary" @click="goBack">返回首页</a-button></template>
    </a-result>
    <!-- 页面头部 -->
    <div class="page-header">
      <a-button class="back-button" size="large" @click="goBack">
        ← 返回首页
      </a-button>
      <a-space size="middle">
        <a-button v-if="isSavedTrip" @click="showShare = true" type="primary">📱 手机打开</a-button>
        <a-button v-if="isSavedTrip" :disabled="editMode || temporaryPlanDirty || !appCapabilities.audit_enabled" :title="temporaryPlanDirty ? temporaryEditBlockedTitle : capabilityTitle('audit_enabled')" @click="startAudit" type="primary" data-testid="audit-entry">🔎 核查行程</a-button>
        <a-button v-if="isSavedTrip" :disabled="editMode || temporaryPlanDirty || !appCapabilities.readiness_enabled" :title="temporaryPlanDirty ? temporaryEditBlockedTitle : capabilityTitle('readiness_enabled')" @click="openFeature('readiness_enabled', 'readiness')" type="primary" data-testid="readiness-entry">✅ 出行准备</a-button>
        <a-button v-if="isSavedTrip" :disabled="editMode || temporaryPlanDirty || !appCapabilities.restaurant_enabled" :title="temporaryPlanDirty ? temporaryEditBlockedTitle : capabilityTitle('restaurant_enabled')" @click="openFeature('restaurant_enabled', 'restaurants')" type="primary" data-testid="restaurant-entry">🍜 查看/调整餐厅建议</a-button>
        <a-button v-if="isSavedTrip && tripPlan?.days.length && tripPlan.days.every(day => day.hotel)" :disabled="editMode || temporaryPlanDirty || !appCapabilities.restaurant_enabled || mealRefreshBusy" :loading="mealRefreshBusy" :title="temporaryPlanDirty ? temporaryEditBlockedTitle : undefined" @click="updateMeals" type="default" data-testid="refresh-meals">{{ mealRefreshBusy ? '餐食更新中' : '更新餐食' }}</a-button>
        <a-button v-if="isSavedTrip" :disabled="editMode || temporaryPlanDirty || !appCapabilities.ticket_enabled" :title="temporaryPlanDirty ? temporaryEditBlockedTitle : capabilityTitle('ticket_enabled')" @click="openFeature('ticket_enabled', 'tickets')" type="primary" data-testid="ticket-entry">🎫 预约票务</a-button>
        <a-button v-if="isSavedTrip" :disabled="editMode || temporaryPlanDirty" :title="temporaryPlanDirty ? temporaryEditBlockedTitle : undefined" @click="openHotels" type="primary" data-testid="hotel-entry" :aria-busy="capabilitiesLoading">🏨 挑选酒店</a-button>
        <a-button v-if="!editMode" :disabled="mealRefreshBusy || restoringServerTrip" @click="toggleEditMode" type="default">
          ✏️ 编辑行程
        </a-button>
        <a-button v-else @click="saveChanges" type="primary">
            💾 {{ isSavedTrip ? '完成临时编辑' : '保存修改' }}
        </a-button>
        <a-button v-if="editMode" @click="cancelEdit" type="default">
          ❌ 取消编辑
        </a-button>

        <!-- 导出按钮 -->
        <a-dropdown v-if="!editMode">
          <template #overlay>
            <a-menu>
              <a-menu-item key="image" @click="exportAsImage">
                📷 导出为图片
              </a-menu-item>
              <a-menu-item key="pdf" @click="exportAsPDF">
                📄 导出为PDF
              </a-menu-item>
            </a-menu>
          </template>
          <a-button type="default">
            📥 导出行程 <DownOutlined />
          </a-button>
        </a-dropdown>
      </a-space>
    </div>

    <a-alert
      v-if="isSavedTrip && temporaryPlanDirty"
      type="warning"
      show-icon
      message="当前行程包含临时改动，仅在本页预览，未保存到服务器。"
      description="恢复服务器最新版本后，才能继续使用核查、酒店、餐厅、补餐和票务操作。"
      data-testid="temporary-edit-warning"
    >
      <template #action>
        <a-button
          type="primary"
          :disabled="editMode || restoringServerTrip"
          :loading="restoringServerTrip"
          @click="restoreServerTrip"
          data-testid="restore-server-trip"
        >恢复服务器最新版本</a-button>
      </template>
    </a-alert>
    <a-alert v-if="temporaryRestoreError" type="error" :message="temporaryRestoreError" show-icon data-testid="temporary-restore-error" />
    <a-alert v-if="mealRefreshNotice" :type="mealRefreshNoticeType" :message="mealRefreshNotice" show-icon data-testid="meal-refresh-notice" />

    <div v-if="tripPlan" class="content-wrapper">
      <!-- 侧边导航 -->
      <div class="side-nav">
        <a-affix :offset-top="80">
          <a-menu mode="inline" :selected-keys="[activeSection]" @click="scrollToSection">
            <a-menu-item key="overview">
              <span>📋 行程概览</span>
            </a-menu-item>
            <a-menu-item key="map">
              <span>📍 景点地图</span>
            </a-menu-item>
            <a-sub-menu key="days" title="📅 每日行程">
              <a-menu-item v-for="(day, index) in tripPlan.days" :key="`day-${index}`">
                第{{ day.day_index + 1 }}天
              </a-menu-item>
            </a-sub-menu>
            <a-menu-item key="weather" v-if="tripPlan.weather_info && tripPlan.weather_info.length > 0">
              <span>🌤️ 天气信息</span>
            </a-menu-item>
          </a-menu>
        </a-affix>
      </div>

      <!-- 主内容区 -->
      <div class="main-content">
        <section class="trip-hero" aria-label="旅程摘要">
          <p class="trip-hero-eyebrow">YOUR JOURNEY</p>
          <h1>{{ tripPlan.city }} · {{ tripPlan.days.length }} 日行程</h1>
          <p class="trip-hero-dates">{{ tripPlan.start_date }} — {{ tripPlan.end_date }}</p>
          <div class="trip-hero-facts">
            <span>{{ tripPlan.days.reduce((total, day) => total + day.attractions.length, 0) }} 处景点</span>
            <span>{{ tripPlan.days[0]?.hotel?.name || '住宿待确定' }}</span>
            <span>{{ tripPlan.days[0]?.transportation || '交通待确定' }}</span>
          </div>
        </section>
        <!-- 顶部信息区:左侧概览,右侧地图 -->
        <div class="top-info-section">
          <!-- 左侧:行程概览和生成来源 -->
          <div class="left-info">
            <!-- 行程概览 -->
            <a-card id="overview" :title="`${tripPlan.city}旅行计划`" :bordered="false" class="overview-card">
              <div class="overview-content">
                <div class="info-item">
                  <span class="info-label">📅 日期:</span>
                  <span class="info-value">{{ tripPlan.start_date }} 至 {{ tripPlan.end_date }}</span>
                </div>
                <div class="info-item">
                  <span class="info-label">💡 建议:</span>
                  <span class="info-value">
                    {{ tripPlan.overall_suggestions }}
                    <a-tag v-if="hasKnowledgeForPointer('/overall_suggestions')" color="blue" class="knowledge-badge">采用本地知识</a-tag>
                  </span>
                  <a-collapse v-if="knowledgeRefsForPointer('/overall_suggestions').length" ghost class="knowledge-inline-detail">
                    <a-collapse-panel key="overview-tip" header="查看本地知识依据">
                      <a-list size="small" :data-source="knowledgeRefsForPointer('/overall_suggestions')">
                        <template #renderItem="{ item: knowledgeRef }">
                          <a-list-item>
                            <div class="knowledge-evidence">
                              <div><strong>{{ knowledgeRef.entity_name }}</strong> · {{ knowledgeUsageLabel(knowledgeRef) }}</div>
                              <div>“{{ knowledgeRef.evidence_text }}”</div>
                              <a :href="knowledgeRef.source_url || undefined" target="_blank" rel="noopener" v-if="knowledgeRef.source_url">来源链接</a>
                            </div>
                          </a-list-item>
                        </template>
                      </a-list>
                    </a-collapse-panel>
                  </a-collapse>
                </div>
              </div>
            </a-card>

            <details v-if="planning" class="secondary-detail" data-testid="planning-detail">
              <summary>生成来源与本地知识 <span>展开查看</span></summary>
            <a-card id="planning-sources" title="🧭 本次生成来源" :bordered="false" class="planning-card">
              <a-alert
                v-if="planning.status === 'partial'"
                type="warning"
                show-icon
                message="本次行程已生成，但部分动态来源不可用；缺失信息保持为未知。"
              />
              <a-alert
                v-else-if="planning.legacy"
                type="info"
                show-icon
                message="这是历史行程，生成时没有保存可信来源记录。"
              />
              <div class="planning-summary">
                <span>状态：{{ planningStatusLabel(planning.status) }}</span>
                <span v-if="!planning.legacy">外部调用：{{ planning.calls_used }}/{{ planning.call_budget }}</span>
              </div>
              <div v-if="hasPlanningKnowledge" class="knowledge-summary">
                <a-tag color="blue">本地知识</a-tag>
                <span>已考虑 {{ planningKnowledgeConsideredCount }} 条，已采用 {{ planningKnowledgeUsedCount }} 条</span>
              </div>
              <a-alert
                v-else-if="planning && !planning.legacy"
                type="info"
                show-icon
                message="本次未召回本地知识（已考虑 0 条，已采用 0 条），仍可继续规划。"
              />
              <a-collapse v-if="knowledgeUsedRefs.length" ghost class="knowledge-run-detail">
                <a-collapse-panel key="knowledge" header="查看已采用的本地知识">
                  <a-list size="small" :data-source="knowledgeUsedRefs">
                    <template #renderItem="{ item: knowledgeRef }">
                      <a-list-item>
                        <div class="knowledge-evidence">
                          <div><strong>{{ knowledgeRef.entity_name }}</strong> · {{ knowledgeUsageLabel(knowledgeRef) }}</div>
                          <div v-if="knowledgeRef.usage_basis === 'entity_recall'" class="source-ref">仅用于召回景点，原声明内容未作为已核查事实。</div>
                          <div>“{{ knowledgeRef.evidence_text }}”</div>
                          <a :href="knowledgeRef.source_url || undefined" target="_blank" rel="noopener" v-if="knowledgeRef.source_url">来源链接</a>
                        </div>
                      </a-list-item>
                    </template>
                  </a-list>
                </a-collapse-panel>
              </a-collapse>
              <a-collapse v-if="planning.sources.length" ghost>
                <a-collapse-panel key="sources" header="查看来源状态">
                  <a-list size="small" :data-source="planning.sources">
                    <template #renderItem="{ item }">
                      <a-list-item>
                        <span>{{ sourcePurposeLabel(item.purpose) }}</span>
                        <a-tag :color="sourceStatusColor(item.status)">{{ planningStatusLabel(item.status) }}</a-tag>
                        <span v-if="item.source_ref" class="source-ref">{{ item.source_ref }}</span>
                        <span v-if="item.error_code" class="source-error">{{ item.error_code }}</span>
                      </a-list-item>
                    </template>
                  </a-list>
                </a-collapse-panel>
              </a-collapse>
            </a-card>
            </details>
          </div>

            <!-- 右侧:地图 -->
          <div class="right-map">
            <a-card id="map" title="📍 景点地图" :bordered="false" class="map-card">
              <a-alert
                v-if="mapError"
                type="error"
                show-icon
                :message="mapError"
                class="map-alert"
              />
              <div v-else-if="mapLoading" class="map-state">
                <a-spin tip="正在加载地图..." />
              </div>
              <div id="amap-container" data-testid="map-container" :data-attraction-count="getMapAttractions().length" style="width: 100%; height: 100%"></div>
              <a-alert
                v-if="!mapLoading && !mapError && mapAttractionCount === 0"
                type="warning"
                show-icon
                message="当前行程没有可定位的景点坐标"
                class="map-alert"
              />
            </a-card>
          </div>
        </div>

        <!-- 每日行程:可折叠 -->
        <a-card title="📅 每日行程" :bordered="false" class="days-card">
          <a-collapse v-model:activeKey="activeDays" accordion>
            <a-collapse-panel
              v-for="(day, index) in tripPlan.days"
              :key="index"
              :id="`day-${index}`"
            >
              <template #header>
                <div class="day-header">
                  <span class="day-title">第{{ day.day_index + 1 }}天</span>
                  <span class="day-date">{{ day.date }}</span>
                </div>
              </template>

              <!-- 行程基本信息 -->
              <div class="day-info">
                <div class="info-row">
                  <span class="label">📝 行程描述:</span>
                  <span class="value">
                    {{ publicDayDescription(day.description) }}
                    <a-tag v-if="hasKnowledgeForPointer(`/days/${day.day_index}/description`)" color="blue" class="knowledge-badge">采用本地知识</a-tag>
                  </span>
                </div>
                <div class="info-row">
                  <span class="label">🚗 交通方式:</span>
                  <span class="value">
                    {{ day.transportation }}
                    <a-tag v-if="hasKnowledgeForPointer(`/days/${day.day_index}/transportation`)" color="blue" class="knowledge-badge">采用本地知识</a-tag>
                  </span>
                </div>
                <div class="info-row">
                  <span class="label">🏨 住宿:</span>
                  <span class="value">
                    {{ day.accommodation }}
                    <a-tag v-if="hasKnowledgeForPointer(`/days/${day.day_index}/accommodation`)" color="blue" class="knowledge-badge">采用本地知识</a-tag>
                  </span>
                </div>
              </div>

              <!-- 景点安排 -->
              <a-divider orientation="left">🎯 景点安排</a-divider>
              <a-list
                :data-source="day.attractions"
                :grid="{ gutter: 16, xs: 1, sm: 1, md: 2, lg: 2, xl: 2, xxl: 2 }"
              >
                <template #renderItem="{ item, index }">
                  <a-list-item>
                    <a-card size="small" class="attraction-card">
                      <template #title>
                        <span>{{ item.name }}</span>
                        <a-tag v-if="hasKnowledgeForAttraction(day.day_index, index)" color="blue" class="knowledge-badge">{{ knowledgeBadgeLabel(day.day_index, index) }}</a-tag>
                      </template>
                      <!-- 编辑模式下的操作按钮 -->
                      <template #extra v-if="editMode">
                        <a-space>
                          <a-button
                            size="small"
                            @click="moveAttraction(day.day_index, index, 'up')"
                            :disabled="index === 0"
                          >
                            ↑
                          </a-button>
                          <a-button
                            size="small"
                            @click="moveAttraction(day.day_index, index, 'down')"
                            :disabled="index === day.attractions.length - 1"
                          >
                            ↓
                          </a-button>
                          <a-button
                            size="small"
                            danger
                            @click="deleteAttraction(day.day_index, index)"
                          >
                            🗑️
                          </a-button>
                        </a-space>
                      </template>

                      <div class="attraction-index-card" aria-hidden="true">
                        <div class="attraction-badge">
                          <span class="badge-number">{{ index + 1 }}</span>
                        </div>
                        <span class="attraction-index-label">行程景点</span>
                        <div v-if="item.ticket_price" class="price-tag">
                          ¥{{ item.ticket_price }}
                        </div>
                      </div>

                      <!-- 编辑模式下可编辑的字段 -->
                      <div v-if="editMode" class="attraction-edit-form">
                        <label class="edit-field">
                          <span>地址</span>
                          <a-input v-model:value="item.address" size="large" />
                        </label>

                        <label class="edit-field edit-field-duration">
                          <span>游览时长（分钟）</span>
                          <a-input-number v-model:value="item.visit_duration" :min="10" :max="480" size="large" />
                        </label>

                        <label class="edit-field">
                          <span>景点描述</span>
                          <a-textarea
                            v-model:value="item.description"
                            :auto-size="{ minRows: 3, maxRows: 7 }"
                            size="large"
                          />
                        </label>
                      </div>

                      <!-- 查看模式 -->
                      <div v-else>
                        <p><strong>地址:</strong> {{ item.address }}</p>
                        <p><strong>游览时长:</strong> {{ item.visit_duration }}分钟</p>
                        <p><strong>描述:</strong> {{ item.description }}</p>
                        <p v-if="item.rating"><strong>评分:</strong> {{ item.rating }}⭐</p>
                      </div>
                      <a-collapse v-if="knowledgeRefsForAttraction(day.day_index, index).length" ghost class="knowledge-inline-detail">
                        <a-collapse-panel key="attraction-knowledge" header="查看本地知识依据">
                          <a-list size="small" :data-source="knowledgeRefsForAttraction(day.day_index, index)">
                            <template #renderItem="{ item: knowledgeRef }">
                              <a-list-item>
                                <div class="knowledge-evidence">
                                  <div><strong>{{ knowledgeRef.entity_name }}</strong> · {{ knowledgeUsageLabel(knowledgeRef) }}</div>
                                  <div v-if="knowledgeRef.usage_basis === 'entity_recall'" class="source-ref">仅用于召回景点，原声明内容未作为已核查事实。</div>
                                  <div>“{{ knowledgeRef.evidence_text }}”</div>
                                  <a :href="knowledgeRef.source_url || undefined" target="_blank" rel="noopener" v-if="knowledgeRef.source_url">来源链接</a>
                                </div>
                              </a-list-item>
                            </template>
                          </a-list>
                        </a-collapse-panel>
                      </a-collapse>
                    </a-card>
                  </a-list-item>
                </template>
              </a-list>

              <!-- 酒店推荐 -->
              <a-divider v-if="day.hotel" orientation="left">🏨 住宿推荐</a-divider>
              <a-card v-if="day.hotel" size="small" class="hotel-card">
                <template #title>
                  <span class="hotel-title">{{ day.hotel.name }}</span>
                </template>
                <a-alert
                  v-if="isFinalHotelSelection"
                  type="success"
                  show-icon
                  message="已按你选择的酒店位置安排本次行程"
                  class="selected-hotel-note"
                  data-testid="selected-hotel-note"
                />
                <a-alert
                  v-else
                  type="info"
                  show-icon
                  message="原计划中的初步住宿建议，不代表 OTA 核查结果"
                  class="legacy-hotel-note"
                  data-testid="preliminary-hotel-note"
                />
                <a-descriptions :column="2" size="small" data-testid="hotel-details">
                  <a-descriptions-item v-if="hasHotelFact(day.hotel.address)" label="地址">{{ day.hotel.address }}</a-descriptions-item>
                  <a-descriptions-item v-if="hasHotelFact(day.hotel.type)" label="类型">{{ day.hotel.type }}</a-descriptions-item>
                  <a-descriptions-item v-if="hasHotelFact(day.hotel.price_range)" label="价格范围">{{ day.hotel.price_range }}</a-descriptions-item>
                  <a-descriptions-item v-if="hasHotelRating(day.hotel.rating)" label="评分">{{ day.hotel.rating }}⭐</a-descriptions-item>
                  <a-descriptions-item v-if="hasHotelFact(day.hotel.distance)" label="距离" :span="2">{{ day.hotel.distance }}</a-descriptions-item>
                </a-descriptions>
              </a-card>

              <!-- 餐饮安排 -->
              <a-divider orientation="left">🍽️ 餐饮安排</a-divider>
              <a-descriptions :column="1" bordered size="small">
                <a-descriptions-item
                  v-for="meal in day.meals"
                  :key="`${meal.type}-${meal.name}`"
                  :label="['lunch', 'dinner'].includes(meal.type) ? `${getMealLabel(meal.type)}候选` : getMealLabel(meal.type)"
                >
                  {{ meal.name }}
                  <span v-if="publicMealDescription(meal.description)" data-testid="meal-description"> - {{ publicMealDescription(meal.description) }}</span>
                </a-descriptions-item>
              </a-descriptions>
            </a-collapse-panel>
          </a-collapse>
        </a-card>

        <details v-if="tripPlan.weather_info && tripPlan.weather_info.length > 0" class="secondary-detail weather-detail" data-testid="weather-detail">
          <summary>天气信息 <span>展开查看</span></summary>
        <a-card id="weather" title="天气信息" style="margin-top: 20px" :bordered="false">
        <a-list
          :data-source="tripPlan.weather_info"
          :grid="{ gutter: 16, column: 3 }"
        >
          <template #renderItem="{ item }">
            <a-list-item>
              <a-card size="small" class="weather-card">
                <div class="weather-date">{{ item.date }}</div>
                <div class="weather-info-row">
                  <span class="weather-icon">☀️</span>
                  <div>
                    <div class="weather-label">白天</div>
                    <div class="weather-value">{{ item.day_weather }} {{ item.day_temp }}°C</div>
                  </div>
                </div>
                <div class="weather-info-row">
                  <span class="weather-icon">🌙</span>
                  <div>
                    <div class="weather-label">夜间</div>
                    <div class="weather-value">{{ item.night_weather }} {{ item.night_temp }}°C</div>
                  </div>
                </div>
                <div class="weather-wind">
                  💨 {{ item.wind_direction }} {{ item.wind_power }}
                </div>
              </a-card>
            </a-list-item>
          </template>
        </a-list>
        </a-card>
        </details>
      </div>
    </div>

    <a-empty v-else description="没有找到旅行计划数据">
      <template #image>
        <div style="font-size: 80px;">🗺️</div>
      </template>
      <template #description>
        <span style="color: #999;">暂无旅行计划数据,请先创建行程</span>
      </template>
      <a-button type="primary" @click="goBack">返回首页创建行程</a-button>
    </a-empty>

    <!-- 回到顶部按钮 -->
    <a-back-top :visibility-height="300">
      <div class="back-top-button">
        ↑
      </div>
    </a-back-top>
    <a-modal v-model:open="showShare" title="在手机上打开" :footer="null" centered>
      <div class="share-panel">
        <img v-if="qrCodeDataUrl" :src="qrCodeDataUrl" alt="行程链接二维码" class="share-qr" />
        <p class="share-url">{{ shareUrl }}</p>
        <a-button type="primary" size="large" @click="copyShareUrl">复制链接</a-button>
        <p class="share-tip">手机与电脑需连接同一网络；扫码后仍需输入共享密码。</p>
      </div>
    </a-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, onBeforeUnmount, onMounted, nextTick } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import { DownOutlined } from '@ant-design/icons-vue'
import html2canvas from 'html2canvas'
import jsPDF from 'jspdf'
import QRCode from 'qrcode'
import { createAudit, createHotelFlow, getAppCapabilities, getRuntimeMapConfig, getSavedTripResponse, listTripVersions, refreshTripMeals, getRestaurantRun, getCurrentRestaurants } from '@/services/api'
import type { AppCapabilities } from '@/services/api'
import type { HotelSelectionMetadata, PlanningKnowledgeRef, PlanningMetadata, TripPlan } from '@/types'
import { createIdempotencyKey } from '@/utils/idempotency'
import { computeExportContentHeight, computeExportPageSlices } from '@/utils/export-pagination'
import { loadRuntimeAMap, RuntimeMapNotConfiguredError } from '@/utils/runtime-map'

const router = useRouter()
const route = useRoute()
const tripPlan = ref<TripPlan | null>(null)
const planning = ref<PlanningMetadata | null>(null)
const hotelSelection = ref<HotelSelectionMetadata | null>(null)
const loadingTrip = ref(true)
const loadError = ref('')
const isSavedTrip = typeof route.params.tripId === 'string'
const showShare = ref(false)
const shareUrl = isSavedTrip ? `${window.location.origin}/trips/${route.params.tripId}` : ''
const qrCodeDataUrl = ref('')
const editMode = ref(false)
const temporaryPlanDirty = ref(false)
const restoringServerTrip = ref(false)
const temporaryRestoreError = ref('')
const temporaryEditBlockedTitle = '请先恢复服务器最新版本；临时改动仅在当前页面预览'
const mealRefreshBusy = ref(false)
const mealRefreshNotice = ref('')
const mealRefreshNoticeType = ref<'info' | 'success' | 'error'>('info')
let mealRefreshTimer: number | undefined
let mealRefreshKey = ''
let viewDisposed = false
const appCapabilities = ref<AppCapabilities>({
  audit_enabled: false,
  restaurant_enabled: false,
  ticket_enabled: false,
  readiness_enabled: false,
  hotel_thin_flow_enabled: false,
})
const capabilitiesLoading = ref(false)
const capabilitiesLoadFailed = ref(false)
const hotelThinFlowEnabled = ref(false)
let auditKey = ''
let hotelFlowKey = ''
let capabilitiesPromise: Promise<void> | undefined
const originalPlan = ref<TripPlan | null>(null)
const activeSection = ref('overview')
const activeDays = ref<number[]>([0]) // 默认展开第一天
const mapLoading = ref(false)
const mapError = ref('')
const mapAttractionCount = ref(0)
let map: any = null
let mapInitGeneration = 0

const destroyCurrentMap = () => {
  const current = map
  map = null
  if (!current) return
  try { current.destroy() } catch { /* SDK teardown must not block navigation. */ }
}

const knowledgeUsedRefs = computed<PlanningKnowledgeRef[]>(() => {
  if (!planning.value || planning.value.legacy) return []
  return planning.value.knowledge?.used_claim_refs || planning.value.used_claim_refs || []
})

const planningKnowledgeConsideredCount = computed(() => {
  if (!planning.value || planning.value.legacy) return 0
  return planning.value.knowledge?.considered_count
    ?? planning.value.knowledge?.considered_claim_ids.length
    ?? planning.value.considered_claim_ids?.length
    ?? 0
})

const planningKnowledgeUsedCount = computed(() => {
  if (!planning.value || planning.value.legacy) return 0
  return planning.value.knowledge?.used_count ?? knowledgeUsedRefs.value.length
})

const hasPlanningKnowledge = computed(() => Boolean(
  planning.value && !planning.value.legacy && (
    planningKnowledgeConsideredCount.value > 0 || planningKnowledgeUsedCount.value > 0
  ),
))

const knowledgeRefsForPointer = (pointer: string): PlanningKnowledgeRef[] =>
  knowledgeUsedRefs.value.filter(item => item.target_pointer === pointer)

const hasKnowledgeForPointer = (pointer: string): boolean => knowledgeRefsForPointer(pointer).length > 0

const hasKnowledgeForAttraction = (dayIndex: number, attractionIndex: number): boolean =>
  hasKnowledgeForPointer(`/days/${dayIndex}/attractions/${attractionIndex}`)

const knowledgeRefsForAttraction = (dayIndex: number, attractionIndex: number): PlanningKnowledgeRef[] =>
  knowledgeRefsForPointer(`/days/${dayIndex}/attractions/${attractionIndex}`)

const knowledgePredicateLabel = (predicate: string): string => ({
  recommendation_reason: '推荐理由',
  suitable_audience: '适合人群',
  suggested_time: '建议时段',
  suggested_duration: '建议时长',
  visit_experience: '体验提示',
  area_combination: '区域组合',
  order_suggestion: '顺序建议',
  transport_suggestion: '交通提示',
  pitfall_tip: '避坑提示',
}[predicate] || predicate)

const knowledgeUsageLabel = (ref: PlanningKnowledgeRef): string =>
  ref.usage_basis === 'entity_recall'
    ? `本地知识召回 · ${knowledgePredicateLabel(ref.predicate)}`
    : `采用本地知识 · ${knowledgePredicateLabel(ref.predicate)}`

const knowledgeBadgeLabel = (dayIndex: number, attractionIndex: number): string =>
  knowledgeRefsForAttraction(dayIndex, attractionIndex).some(ref => ref.usage_basis === 'entity_recall')
    ? '本地知识召回'
    : '采用本地知识'

const isFinalHotelSelection = computed(() => hotelSelection.value?.status === 'user_selected')

const hasHotelFact = (value: unknown): boolean => {
  if (value === null || value === undefined) return false
  if (typeof value === 'number') return Number.isFinite(value) && value > 0
  const text = String(value).trim()
  const normalized = text.toLocaleLowerCase()
  return Boolean(text)
    && !['unknown', 'unavailable', 'n/a', 'null', 'undefined', '-', '--'].includes(normalized)
    && !/(?:未知|暂无|待核实)/u.test(text)
    && !/^0(?:\.0+)?\s*(?:元|分|星|⭐|m|米|km|公里)?$/iu.test(text.replace(/^[¥￥]/u, ''))
}

const hasHotelRating = (value: unknown): boolean => {
  if (!hasHotelFact(value)) return false
  const text = String(value).trim().replace(/\s+/g, '')
  return !/^0(?:\.0+)?(?:分|星|⭐)?$/u.test(text)
}

onMounted(async () => {
  void loadAppCapabilities()
  if (shareUrl) qrCodeDataUrl.value = await QRCode.toDataURL(shareUrl, { width: 260, margin: 1 })
  try {
    if (isSavedTrip) {
      const response = await getSavedTripResponse(String(route.params.tripId))
      tripPlan.value = response.data as TripPlan
      planning.value = response.planning || null
      hotelSelection.value = response.hotel_selection || null
      void resumeMealRefresh()
    } else {
      const data = sessionStorage.getItem('tripPlan')
      if (!data) throw new Error('旧版临时行程不存在，请重新生成')
      tripPlan.value = JSON.parse(data)
    }

    // 地图在行程数据可用后初始化；景点不再请求模糊匹配图片。
    await nextTick()
    void initMap()
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : '行程数据无效'
  } finally { loadingTrip.value = false }
})

async function startAudit() {
  if (editMode.value || temporaryPlanDirty.value || !isSavedTrip || !appCapabilities.value.audit_enabled) return
  auditKey ||= createIdempotencyKey('audit')
  try {
    const run = await createAudit(String(route.params.tripId), auditKey)
    await router.push(`/trips/${route.params.tripId}/audits/${run.id}`)
  } catch (error) {
    message.error(error instanceof Error ? error.message : '创建核查失败')
  }
}

async function pollMealRefresh(runId: string) {
  if (viewDisposed) return
  try {
    const run = await getRestaurantRun(runId)
    if (viewDisposed) return
    const projection = run.summary?.meal_projection as { status?: string; result_trip_version_id?: string; error_code?: string } | undefined
    if (projection?.status === 'ready' && projection.result_trip_version_id) {
      const response = await getSavedTripResponse(String(route.params.tripId))
      if (viewDisposed) return
      tripPlan.value = response.data as TripPlan
      planning.value = response.planning || null
      hotelSelection.value = response.hotel_selection || null
      mealRefreshBusy.value = false
      mealRefreshKey = ''
      mealRefreshNoticeType.value = 'success'
      mealRefreshNotice.value = '餐食已更新，完整行程已加载。酒店和景点沿用原选择。'
        + (run.status === 'partial' ? '部分餐次或门店位置仍需确认。' : '')
      return
    }
    if (['failed', 'cancelled', 'stale'].includes(run.status) || ['failed', 'stale'].includes(projection?.status || '')) {
      mealRefreshKey = ''
      throw new Error('餐食更新未完成，原行程仍可查看。请刷新后重试。')
    }
    mealRefreshTimer = window.setTimeout(() => { void pollMealRefresh(runId) }, 1500)
  } catch (error) {
    if (viewDisposed) return
    mealRefreshBusy.value = false
    mealRefreshNoticeType.value = 'error'
    mealRefreshNotice.value = error instanceof Error ? error.message : '暂时无法读取餐食更新进度，请刷新后重试。'
  }
}

async function resumeMealRefresh() {
  try {
    await loadAppCapabilities()
    if (viewDisposed || !appCapabilities.value.restaurant_enabled) return
    const run = await getCurrentRestaurants(String(route.params.tripId))
    if (viewDisposed || run.config?.project_meals !== true) return
    const projection = run.summary?.meal_projection as { status?: string } | undefined
    if (['queued', 'running'].includes(run.status) || (['ready', 'partial'].includes(run.status) && !projection)) {
      mealRefreshBusy.value = true
      mealRefreshNoticeType.value = 'info'
      mealRefreshNotice.value = '餐食正在更新，完成后会自动加载完整行程。'
      void pollMealRefresh(run.id)
    }
  } catch { /* No restaurant run is a normal state for older trips. */ }
}

async function updateMeals() {
  if (editMode.value || temporaryPlanDirty.value || mealRefreshBusy.value || !appCapabilities.value.restaurant_enabled) return
  mealRefreshBusy.value = true
  mealRefreshNoticeType.value = 'info'
  mealRefreshNotice.value = '正在更新餐食，酒店与景点沿用原选择。完成后自动加载新的完整行程。'
  try {
    const versions = await listTripVersions(String(route.params.tripId))
    const current = versions.find(item => item.is_current)
    if (!current) throw new Error('无法确定当前行程，请刷新后重试。')
    mealRefreshKey ||= createIdempotencyKey('meal-refresh')
    const created = await refreshTripMeals(String(route.params.tripId), current.trip_version_id, mealRefreshKey)
    if (!viewDisposed) void pollMealRefresh(created.run_id)
  } catch (error) {
    if (viewDisposed) return
    mealRefreshBusy.value = false
    mealRefreshNoticeType.value = 'error'
    mealRefreshNotice.value = error instanceof Error ? error.message : '餐食更新未启动，请刷新后重试。'
  }
}

function openFeature(capability: Exclude<keyof AppCapabilities, 'hotel_thin_flow_enabled'>, suffix: string) {
  if (editMode.value || temporaryPlanDirty.value || !isSavedTrip || !appCapabilities.value[capability]) return
  void router.push(`/trips/${route.params.tripId}/${suffix}`)
}

function capabilityTitle(capability: Exclude<keyof AppCapabilities, 'hotel_thin_flow_enabled'>): string | undefined {
  if (appCapabilities.value[capability]) return undefined
  if (capabilitiesLoading.value) return '正在确认功能状态'
  if (capabilitiesLoadFailed.value) return '功能状态暂时不可用，请稍后再试'
  return '该功能当前未启用'
}

const planningStatusLabel = (status: string): string => ({
  success: '完整',
  partial: '部分来源不可用',
  unavailable: '不可用',
  failed: '失败',
  legacy: '历史行程',
}[status] || status)

const sourcePurposeLabel = (purpose: string): string => ({
  attractions: '景点事实',
  knowledge_attractions: '本地景点核验',
  weather: '天气',
  route: '路线',
}[purpose] || purpose)

const sourceStatusColor = (status: string): string => ({
  success: 'green',
  partial: 'orange',
  unavailable: 'default',
  failed: 'red',
}[status] || 'default')

async function openHotels() {
  if (!isSavedTrip || editMode.value || temporaryPlanDirty.value) return
  await loadAppCapabilities()
  if (hotelThinFlowEnabled.value) {
    hotelFlowKey ||= createIdempotencyKey('hotel-flow')
    try {
      const created = await createHotelFlow(String(route.params.tripId), hotelFlowKey)
      await router.push(`/hotel-flow/${encodeURIComponent(created.session_id)}`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '打开酒店流程失败')
    }
    return
  }
  await router.push(`/trips/${route.params.tripId}/hotels`)
}

async function loadAppCapabilities() {
  if (!isSavedTrip) return
  if (capabilitiesPromise) return capabilitiesPromise
  capabilitiesLoading.value = true
  capabilitiesLoadFailed.value = false
  capabilitiesPromise = (async () => {
    try {
      const capabilities = await getAppCapabilities()
      appCapabilities.value = capabilities
      hotelThinFlowEnabled.value = capabilities.hotel_thin_flow_enabled
    } catch {
      capabilitiesLoadFailed.value = true
      appCapabilities.value = {
        audit_enabled: false,
        restaurant_enabled: false,
        ticket_enabled: false,
        readiness_enabled: false,
        hotel_thin_flow_enabled: false,
      }
      // A capability read failure deliberately preserves the legacy hotel entry.
      hotelThinFlowEnabled.value = false
    } finally {
      capabilitiesLoading.value = false
    }
  })()
  return capabilitiesPromise
}

onBeforeUnmount(() => {
  viewDisposed = true
  mapInitGeneration += 1
  if (mealRefreshTimer !== undefined) window.clearTimeout(mealRefreshTimer)
  destroyCurrentMap()
})

const goBack = () => {
  router.push('/')
}

// 滚动到指定区域
const scrollToSection = ({ key }: { key: string }) => {
  activeSection.value = key
  const element = document.getElementById(key)
  if (element) {
    const parentDetails = element.closest('details')
    if (parentDetails) parentDetails.open = true
    requestAnimationFrame(() => element.scrollIntoView({ behavior: 'smooth', block: 'start' }))
  }
}

// 切换编辑模式
const toggleEditMode = () => {
  if (restoringServerTrip.value || mealRefreshBusy.value) return
  editMode.value = true
  // 保存原始数据用于取消编辑
  originalPlan.value = JSON.parse(JSON.stringify(tripPlan.value))
  message.info('进入编辑模式')
}

// 保存修改
const saveChanges = () => {
  const changed = Boolean(originalPlan.value && JSON.stringify(tripPlan.value) !== JSON.stringify(originalPlan.value))
  editMode.value = false
  originalPlan.value = null
  // 更新sessionStorage
  if (tripPlan.value && !isSavedTrip) {
    sessionStorage.setItem('tripPlan', JSON.stringify(tripPlan.value))
  }
  if (isSavedTrip && changed) temporaryPlanDirty.value = true
  message.success(isSavedTrip
    ? changed ? '临时改动仅在当前页面预览，未保存到服务器' : '编辑已完成，行程没有变化'
    : '修改已保存到当前浏览器')

  // 重新初始化地图以反映更改
  refreshMapForCurrentPlan()
}

// 取消编辑
const cancelEdit = () => {
  if (originalPlan.value) {
    tripPlan.value = JSON.parse(JSON.stringify(originalPlan.value))
  }
  editMode.value = false
  originalPlan.value = null
  message.info('已取消编辑')
  refreshMapForCurrentPlan()
}

async function restoreServerTrip() {
  if (!isSavedTrip || editMode.value || restoringServerTrip.value) return
  restoringServerTrip.value = true
  temporaryRestoreError.value = ''
  try {
    const response = await getSavedTripResponse(String(route.params.tripId))
    if (viewDisposed) return
    tripPlan.value = response.data as TripPlan
    planning.value = response.planning || null
    hotelSelection.value = response.hotel_selection || null
    originalPlan.value = null
    temporaryPlanDirty.value = false
    await refreshMapForCurrentPlan()
    if (viewDisposed) return
    message.success('已恢复服务器保存的最新行程版本')
  } catch (error) {
    if (viewDisposed) return
    temporaryRestoreError.value = error instanceof Error ? error.message : '恢复服务器行程失败，请稍后重试。'
  } finally {
    if (!viewDisposed) restoringServerTrip.value = false
  }
}

async function refreshMapForCurrentPlan() {
  mapInitGeneration += 1
  destroyCurrentMap()
  await nextTick()
  if (!viewDisposed && tripPlan.value) void initMap()
}

// 删除景点
const deleteAttraction = (dayIndex: number, attrIndex: number) => {
  if (!tripPlan.value) return

  const day = tripPlan.value.days[dayIndex]
  if (day.attractions.length <= 1) {
    message.warning('每天至少需要保留一个景点')
    return
  }

  day.attractions.splice(attrIndex, 1)
  message.success('景点已删除')
}

// 移动景点顺序
const moveAttraction = (dayIndex: number, attrIndex: number, direction: 'up' | 'down') => {
  if (!tripPlan.value) return

  const day = tripPlan.value.days[dayIndex]
  const attractions = day.attractions

  if (direction === 'up' && attrIndex > 0) {
    [attractions[attrIndex], attractions[attrIndex - 1]] = [attractions[attrIndex - 1], attractions[attrIndex]]
  } else if (direction === 'down' && attrIndex < attractions.length - 1) {
    [attractions[attrIndex], attractions[attrIndex + 1]] = [attractions[attrIndex + 1], attractions[attrIndex]]
  }
}

const getMealLabel = (type: string): string => {
  const labels: Record<string, string> = {
    breakfast: '早餐',
    lunch: '午餐',
    dinner: '晚餐',
    snack: '小吃'
  }
  return labels[type] || type
}




const appendExportText = (parent: HTMLElement, tagName: string, value: unknown, className = ''): HTMLElement => {
  const element = document.createElement(tagName)
  if (className) element.className = className
  element.textContent = String(value ?? '')
  parent.appendChild(element)
  return element
}

const appendExportField = (parent: HTMLElement, label: string, value: unknown): void => {
  if (value === null || value === undefined) return
  const text = String(value).trim()
  if (!text) return
  const row = document.createElement('p')
  row.style.margin = '6px 0'
  row.style.lineHeight = '1.55'
  const name = document.createElement('strong')
  name.textContent = `${label}：`
  const content = document.createElement('span')
  content.textContent = text
  row.append(name, content)
  parent.appendChild(row)
}

const buildExportDaysContent = (plan: TripPlan): HTMLElement => {
  const daysContent = document.createElement('div')
  daysContent.dataset.testid = 'trip-export-days'
  daysContent.style.display = 'block'

  plan.days.forEach(day => {
    const section = document.createElement('section')
    section.dataset.exportDay = String(day.day_index + 1)
    section.dataset.exportBreakAfter = 'true'
    section.style.backgroundColor = '#ffffff'
    section.style.border = '1px solid rgba(128,111,89,.18)'
    section.style.borderRadius = '14px'
    section.style.padding = '18px'
    section.style.margin = '0 0 18px'
    section.style.boxShadow = '0 2px 8px rgba(0, 0, 0, .06)'

    const heading = appendExportText(section, 'h2', `第${day.day_index + 1}天 · ${day.date}`)
    heading.style.margin = '0 0 12px'
    heading.style.color = '#315b50'
    heading.style.fontSize = '22px'

    const dayInfo = document.createElement('div')
    dayInfo.dataset.exportBreakAfter = 'true'
    dayInfo.style.marginBottom = '14px'
    appendExportField(dayInfo, '行程描述', publicDayDescription(day.description))
    appendExportField(dayInfo, '交通方式', day.transportation)
    appendExportField(dayInfo, '住宿安排', day.accommodation)
    section.appendChild(dayInfo)

    const attractionHeading = appendExportText(section, 'h3', '🎯 景点安排')
    attractionHeading.style.margin = '14px 0 8px'
    for (const [index, attraction] of day.attractions.entries()) {
      const card = document.createElement('article')
      card.dataset.exportBreakAfter = 'true'
      card.style.border = '1px solid #e6e9ed'
      card.style.borderRadius = '10px'
      card.style.padding = '12px 14px'
      card.style.marginBottom = '10px'
      const attractionTitle = appendExportText(card, 'h4', `${index + 1}. ${attraction.name || '景点'}`)
      attractionTitle.style.margin = '0 0 8px'
      appendExportField(card, '地址', attraction.address)
      if (Number.isFinite(attraction.visit_duration) && attraction.visit_duration > 0) {
        appendExportField(card, '游览时长', `${attraction.visit_duration}分钟`)
      }
      appendExportField(card, '描述', attraction.description)
      if (typeof attraction.ticket_price === 'number' && Number.isFinite(attraction.ticket_price) && attraction.ticket_price > 0) {
        appendExportField(card, '门票参考', `¥${attraction.ticket_price}`)
      }
      if (hasHotelRating(attraction.rating)) appendExportField(card, '评分', `${attraction.rating}⭐`)
      section.appendChild(card)
    }

    if (day.hotel) {
      const hotelHeading = appendExportText(section, 'h3', '🏨 住宿推荐')
      hotelHeading.style.margin = '16px 0 8px'
      const hotel = document.createElement('article')
      hotel.dataset.exportBreakAfter = 'true'
      hotel.style.backgroundColor = '#e3f2fd'
      hotel.style.borderRadius = '10px'
      hotel.style.padding = '12px 14px'
      appendExportText(hotel, 'h4', hasHotelFact(day.hotel.name) ? day.hotel.name : '住宿待确认')
      appendExportText(
        hotel,
        'p',
        isFinalHotelSelection.value
          ? '已按你选择的酒店位置安排本次行程'
          : '原计划中的初步住宿建议，不代表 OTA 核查结果',
      )
      if (hasHotelFact(day.hotel.address)) appendExportField(hotel, '地址', day.hotel.address)
      if (hasHotelFact(day.hotel.type)) appendExportField(hotel, '类型', day.hotel.type)
      if (hasHotelFact(day.hotel.price_range)) appendExportField(hotel, '价格范围', day.hotel.price_range)
      if (hasHotelRating(day.hotel.rating)) appendExportField(hotel, '评分', `${day.hotel.rating}⭐`)
      if (hasHotelFact(day.hotel.distance)) appendExportField(hotel, '距离', day.hotel.distance)
      section.appendChild(hotel)
    }

    const mealsHeading = appendExportText(section, 'h3', '🍽️ 餐饮安排')
    mealsHeading.style.margin = '16px 0 8px'
    const meals = (day.meals || []).filter(meal => hasHotelFact(meal.name))
    if (!meals.length) {
      const emptyMeals = appendExportText(section, 'p', '暂无已保存的餐食候选。')
      emptyMeals.dataset.exportBreakAfter = 'true'
    }
    for (const meal of meals) {
      const mealCard = document.createElement('article')
      mealCard.dataset.exportBreakAfter = 'true'
      mealCard.style.borderTop = '1px solid #e6e9ed'
      mealCard.style.padding = '8px 0'
      const mealLabel = ['lunch', 'dinner'].includes(meal.type) ? `${getMealLabel(meal.type)}候选` : getMealLabel(meal.type)
      appendExportField(mealCard, mealLabel, meal.name)
      if (hasHotelFact(meal.address)) appendExportField(mealCard, '地址', meal.address)
      appendExportField(mealCard, '说明', publicMealDescription(meal.description))
      section.appendChild(mealCard)
    }

    daysContent.appendChild(section)
  })

  return daysContent
}

const normalizeExportStyles = (container: HTMLElement): void => {
  const hotelCards = container.querySelectorAll('.hotel-card')
  hotelCards.forEach(card => {
    const head = card.querySelector('.ant-card-head') as HTMLElement | null
    if (head) head.style.setProperty('background-color', '#1976d2')
    const hotelCard = card as HTMLElement
    hotelCard.style.setProperty('background-color', '#e3f2fd')
  })

  container.querySelectorAll('.weather-card').forEach(card => {
    const weatherCard = card as HTMLElement
    weatherCard.style.setProperty('background-color', '#e0f7fa')
  })
  container.querySelectorAll('.ant-card-head').forEach(head => {
    const headEl = head as HTMLElement
    headEl.style.setProperty('background-color', '#667eea')
    headEl.style.setProperty('color', '#ffffff')
    headEl.style.setProperty('padding', '16px 24px')
    headEl.style.setProperty('font-size', '18px')
    headEl.style.setProperty('font-weight', '600')
  })
  container.querySelectorAll('.ant-card-body').forEach(body => {
    const bodyEl = body as HTMLElement
    bodyEl.style.setProperty('background-color', '#ffffff')
    bodyEl.style.setProperty('padding', '24px')
  })
  container.querySelectorAll('.ant-card').forEach(card => {
    const cardEl = card as HTMLElement
    cardEl.className = ''
    cardEl.style.setProperty('background-color', '#ffffff')
    cardEl.style.setProperty('border-radius', '12px')
    cardEl.style.setProperty('box-shadow', '0 4px 12px rgba(0, 0, 0, 0.1)')
    cardEl.style.setProperty('margin-bottom', '20px')
    cardEl.style.setProperty('overflow', 'hidden')
  })
}

const buildExportContainer = (source: HTMLElement, plan: TripPlan): HTMLElement => {
  const container = document.createElement('div')
  container.dataset.testid = 'trip-export-container'
  container.style.width = `${source.offsetWidth}px`
  container.style.backgroundColor = '#f5f7fa'
  container.style.padding = '20px'
  for (const child of Array.from(source.childNodes)) container.appendChild(child.cloneNode(true))

  container.querySelectorAll('[data-testid="planning-detail"]').forEach(detail => detail.remove())
  const weatherDetail = container.querySelector('details.weather-detail') as HTMLDetailsElement | null
  if (weatherDetail) {
    weatherDetail.open = true
    weatherDetail.dataset.exportBreakAfter = 'true'
  }

  const daysCard = container.querySelector('.days-card')
  const accordion = daysCard?.querySelector('.ant-collapse')
  if (!daysCard || !accordion) throw new Error('未找到每日行程元素')
  accordion.replaceWith(buildExportDaysContent(plan))

  const mapCanvas = source.querySelector('#amap-container canvas') as HTMLCanvasElement | null
  const sourceMapContainer = source.querySelector<HTMLElement>('#amap-container')
  const exportMapContainer = container.querySelector<HTMLElement>('#amap-container')
  const exportMapCard = container.querySelector('.map-card')
  if (mapCanvas && exportMapContainer) {
    const sourceMapBounds = sourceMapContainer?.getBoundingClientRect()
    if (sourceMapBounds && sourceMapBounds.width > 0 && sourceMapBounds.height > 0) {
      // The card classes are removed below for export styling; preserve the source map's laid-out size.
      exportMapContainer.style.width = `${sourceMapBounds.width}px`
      exportMapContainer.style.height = `${sourceMapBounds.height}px`
    }
    const mapImage = document.createElement('img')
    mapImage.src = mapCanvas.toDataURL('image/png')
    mapImage.alt = '行程地图'
    mapImage.style.width = '100%'
    mapImage.style.height = '100%'
    mapImage.style.objectFit = 'cover'
    exportMapContainer.replaceChildren(mapImage)
  } else exportMapCard?.remove()

  container.querySelectorAll<HTMLElement>(
    '.trip-hero, .top-info-section, .map-card, .days-card',
  ).forEach(element => { element.dataset.exportBreakAfter = 'true' })
  if (!mapCanvas || !exportMapContainer) {
    const overviewCard = container.querySelector<HTMLElement>('.overview-card')
    if (overviewCard) overviewCard.dataset.exportBreakAfter = 'true'
  }

  normalizeExportStyles(container)
  container.style.position = 'absolute'
  container.style.left = '-9999px'
  container.style.top = '0'
  document.body.appendChild(container)
  return container
}

type ExportCanvasCapture = { canvas: HTMLCanvasElement; safeBreakpoints: number[]; contentHeight: number }

const captureExportCanvas = async (): Promise<ExportCanvasCapture> => {
  const source = document.querySelector('.main-content') as HTMLElement | null
  if (!source) throw new Error('未找到内容元素')
  const plan = tripPlan.value
  if (!plan) throw new Error('未找到行程数据')
  const container = buildExportContainer(source, plan)
  try {
    const canvas = await html2canvas(container, {
      backgroundColor: '#f5f7fa',
      scale: 2,
      logging: false,
      useCORS: true,
      allowTaint: true,
    })
    const containerTop = container.getBoundingClientRect().top
    const layoutHeight = Math.max(container.scrollHeight, 1)
    const pixelsPerCssPixel = canvas.height / layoutHeight
    const safeBreakpoints = Array.from(container.querySelectorAll<HTMLElement>('[data-export-break-after]'))
      .map(element => Math.ceil((element.getBoundingClientRect().bottom - containerTop) * pixelsPerCssPixel))
    // Direct blocks cover the hero, overview/map, full days card, and optional weather detail.
    const contentBottoms = Array.from(container.children)
      .map(element => (element.getBoundingClientRect().bottom - containerTop) * pixelsPerCssPixel)
    const contentHeight = computeExportContentHeight(canvas.height, contentBottoms)
    return { canvas, safeBreakpoints, contentHeight }
  } finally {
    container.remove()
  }
}

// 导出为图片
const exportAsImage = async () => {
  try {
    message.loading({ content: '正在生成图片...', key: 'export', duration: 0 })
    const { canvas } = await captureExportCanvas()
    const link = document.createElement('a')
    link.download = `旅行计划_${tripPlan.value?.city}_${new Date().getTime()}.png`
    link.href = canvas.toDataURL('image/png')
    link.click()
    message.success({ content: '图片导出成功!', key: 'export' })
  } catch (error: any) {
    console.error('导出图片失败:', error)
    message.error({ content: `导出图片失败: ${error.message}`, key: 'export' })
  }
}

// 导出为PDF
const exportAsPDF = async () => {
  try {
    message.loading({ content: '正在生成PDF...', key: 'export', duration: 0 })
    const { canvas, safeBreakpoints, contentHeight } = await captureExportCanvas()
    const pdf = new jsPDF({
      orientation: 'portrait',
      unit: 'mm',
      format: 'a4',
      compress: true,
    })

    const imgWidth = 210
    const maxPageHeight = Math.floor((canvas.width * 297) / imgWidth)
    const slices = computeExportPageSlices(contentHeight, maxPageHeight, safeBreakpoints)
    for (const [index, slice] of slices.entries()) {
      if (index > 0) pdf.addPage()
      const sliceHeight = slice.end - slice.start
      const pageCanvas = document.createElement('canvas')
      pageCanvas.width = canvas.width
      pageCanvas.height = sliceHeight
      const context = pageCanvas.getContext('2d')
      if (!context) throw new Error('无法创建PDF分页画布')
      context.drawImage(canvas, 0, slice.start, canvas.width, sliceHeight, 0, 0, canvas.width, sliceHeight)
      const imageHeight = (sliceHeight * imgWidth) / canvas.width
      pdf.addImage(pageCanvas.toDataURL('image/png'), 'PNG', 0, 0, imgWidth, imageHeight, undefined, 'FAST')
    }

    pdf.save(`旅行计划_${tripPlan.value?.city}_${new Date().getTime()}.pdf`)
    message.success({ content: 'PDF导出成功!', key: 'export' })
  } catch (error: any) {
    console.error('导出PDF失败:', error)
    message.error({ content: `导出PDF失败: ${error.message}`, key: 'export' })
  }
}

// 初始化地图
const initMap = async () => {
  if (viewDisposed) return
  const generation = ++mapInitGeneration
  const isCurrent = () => !viewDisposed && generation === mapInitGeneration
  destroyCurrentMap()
  mapLoading.value = true
  mapError.value = ''
  mapAttractionCount.value = 0

  try {
    const runtimeConfig = await getRuntimeMapConfig()
    if (!isCurrent()) return
    const AMap = await loadRuntimeAMap(runtimeConfig)
    if (!isCurrent()) return

    const attractions = getMapAttractions()
    const firstLocation = attractions[0]?.location

    // 创建地图实例
    const createdMap = new AMap.Map('amap-container', {
      zoom: 12,
      center: firstLocation
        ? [firstLocation.longitude, firstLocation.latitude]
        : [116.397128, 39.916527],
      viewMode: '3D'
    })
    if (!isCurrent()) {
      try { createdMap.destroy() } catch { /* Ignore a map created after invalidation. */ }
      return
    }
    map = createdMap

    // 添加景点标记
    addAttractionMarkers(AMap)

    if (isCurrent()) mapLoading.value = false
  } catch (error) {
    if (!isCurrent()) return
    destroyCurrentMap()
    mapLoading.value = false
    if (error instanceof RuntimeMapNotConfiguredError) {
      mapError.value = error.message
    } else {
      mapError.value = '地图暂不可用，行程内容仍可查看。请检查电脑 API 设置或服务状态。'
    }
  }
}

const publicDayDescription = (value?: string | null): string => {
  if (!value) return ''
  if (/\b(?:opaque\s+)?(?:attraction_)?tokens?\b/i.test(value)) {
    return '已按当天景点顺序调整路线，尽量减少折返。'
  }
  return value
}

const internalMealMarkers = [
  '本餐核验候选不足', '跨餐次复用', '同名全程最多',
  '为满足最低候选数', '保底类型', 'fallback_reused',
  '该高德POI也以其他名称候选出现', '共享全程最多两次的复用上限'
]

const publicMealDescription = (value?: string | null): string => {
  if (!value) return ''
  return value.split('；').map(section => section.split('、')
    .map(piece => piece.trim())
    .filter(piece => piece && !internalMealMarkers.some(marker => piece.includes(marker)))
    .join('、'))
    .filter(Boolean)
    .join('；')
}

const copyShareUrl = async () => {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(shareUrl)
    } else {
      const textarea = document.createElement('textarea')
      textarea.value = shareUrl
      textarea.style.position = 'fixed'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.select()
      if (!document.execCommand('copy')) throw new Error('copy failed')
      textarea.remove()
    }
    message.success('链接已复制')
  } catch { message.error('自动复制失败，请长按上方链接复制') }
}

type MapAttraction = {
  name: string
  address: string
  description: string
  visit_duration: number
  location: { longitude: number; latitude: number }
  dayIndex: number
  attrIndex: number
}

const getMapAttractions = (): MapAttraction[] => {
  if (!tripPlan.value) return []

  const attractions: MapAttraction[] = []
  tripPlan.value.days.forEach((day, dayIndex) => {
    day.attractions.forEach((attraction, attrIndex) => {
      const longitude = Number(attraction.location?.longitude)
      const latitude = Number(attraction.location?.latitude)
      if (
        Number.isFinite(longitude) &&
        Number.isFinite(latitude) &&
        longitude >= -180 &&
        longitude <= 180 &&
        latitude >= -90 &&
        latitude <= 90
      ) {
        attractions.push({
          ...attraction,
          location: { longitude, latitude },
          dayIndex,
          attrIndex
        })
      }
    })
  })
  return attractions
}

const escapeHtml = (value: unknown): string => {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

// 添加景点标记
const addAttractionMarkers = (AMap: any) => {
  const markers: any[] = []
  const allAttractions = getMapAttractions()
  mapAttractionCount.value = allAttractions.length

  // 创建标记
  allAttractions.forEach((attraction, index) => {
    const marker = new AMap.Marker({
      position: [attraction.location.longitude, attraction.location.latitude],
      title: attraction.name,
      label: {
        content: `<div style="background: #4CAF50; color: white; padding: 4px 8px; border-radius: 4px; font-size: 12px;">${index + 1}</div>`,
        offset: new AMap.Pixel(0, -30)
      }
    })

    // 创建信息窗口
    const infoWindow = new AMap.InfoWindow({
        content: `
        <div style="padding: 10px;">
          <h4 style="margin: 0 0 8px 0;">${escapeHtml(attraction.name)}</h4>
          <p style="margin: 4px 0;"><strong>地址:</strong> ${escapeHtml(attraction.address)}</p>
          <p style="margin: 4px 0;"><strong>游览时长:</strong> ${attraction.visit_duration}分钟</p>
          <p style="margin: 4px 0;"><strong>描述:</strong> ${escapeHtml(attraction.description)}</p>
          <p style="margin: 4px 0; color: #1890ff;"><strong>第${attraction.dayIndex + 1}天 景点${attraction.attrIndex + 1}</strong></p>
        </div>
      `,
      offset: new AMap.Pixel(0, -30)
    })

    // 点击标记显示信息窗口
    marker.on('click', () => {
      infoWindow.open(map, marker.getPosition())
    })

    markers.push(marker)
  })

  // 添加标记到地图
  map.add(markers)

  // 自动调整视野以包含所有标记
  if (allAttractions.length > 0) {
    map.setFitView(markers)
  }

  // 绘制路线
  drawRoutes(AMap, allAttractions)
}

// 绘制路线
const drawRoutes = (AMap: any, attractions: any[]) => {
  if (attractions.length < 2) return

  // 按天分组绘制路线
  const dayGroups: any = {}
  attractions.forEach(attr => {
    if (!dayGroups[attr.dayIndex]) {
      dayGroups[attr.dayIndex] = []
    }
    dayGroups[attr.dayIndex].push(attr)
  })

  // 为每天的景点绘制路线
  Object.values(dayGroups).forEach((dayAttractions: any) => {
    if (dayAttractions.length < 2) return

    const path = dayAttractions.map((attr: any) => [
      attr.location.longitude,
      attr.location.latitude
    ])

    const polyline = new AMap.Polyline({
      path: path,
      strokeColor: '#1890ff',
      strokeWeight: 4,
      strokeOpacity: 0.8,
      strokeStyle: 'solid',
      showDir: true // 显示方向箭头
    })

    map.add(polyline)
  })
}
</script>

<style scoped>
.result-container {
  min-height: 100vh;
  background: linear-gradient(135deg, #f5f7fa 0%, #c3cfe2 100%);
  padding: 40px 20px;
}

.page-header {
  max-width: 1200px;
  margin: 0 auto 30px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  animation: fadeInDown 0.6s ease-out;
}

.back-button {
  border-radius: 8px;
  font-weight: 500;
}

/* 内容布局 */
.content-wrapper {
  max-width: 1400px;
  margin: 0 auto;
  display: flex;
  gap: 24px;
}

.side-nav {
  width: 240px;
  flex-shrink: 0;
}

.side-nav :deep(.ant-menu) {
  border-radius: 12px;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.08);
  background: white;
}

.side-nav :deep(.ant-menu-item) {
  margin: 4px 8px;
  border-radius: 8px;
  transition: all 0.3s ease;
}

.side-nav :deep(.ant-menu-item-selected) {
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  color: white;
}

.side-nav :deep(.ant-menu-item:hover) {
  background: rgba(102, 126, 234, 0.1);
}

.main-content {
  flex: 1;
  min-width: 0;
}

/* 无图片的可信景点序号块 */
.attraction-index-card {
  position: relative;
  min-height: 72px;
  margin-bottom: 14px;
  padding: 16px 18px 16px 68px;
  display: flex;
  align-items: center;
  border: 1px solid rgba(128, 111, 89, .20);
  border-radius: 14px;
  background:
    radial-gradient(circle at 82% 35%, rgba(199,119,74,.10), transparent 26%),
    linear-gradient(120deg, rgba(63,102,90,.08), rgba(255,253,248,.74));
  overflow: hidden;
}

.attraction-index-label {
  color: #6f766f;
  font: 650 12px/1.2 var(--journey-serif);
  letter-spacing: .16em;
}

.attraction-badge {
  position: absolute;
  top: 17px;
  left: 18px;
  background: var(--journey-green);
  color: white;
  width: 36px;
  height: 36px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-weight: bold;
  box-shadow: none;
}

.badge-number {
  font-size: 18px;
}

.price-tag {
  position: absolute;
  top: 20px;
  right: 16px;
  background: var(--journey-terracotta);
  color: white;
  padding: 4px 12px;
  border-radius: 12px;
  font-weight: bold;
  font-size: 14px;
  box-shadow: none;
}

/* 天气卡片样式 */
.weather-card {
  background: linear-gradient(135deg, #e0f7fa 0%, #b2ebf2 100%);
  border: none !important;
  transition: all 0.3s ease;
}

.weather-card:hover {
  transform: translateY(-4px);
  box-shadow: 0 8px 16px rgba(0, 0, 0, 0.15);
}

.weather-date {
  font-size: 16px;
  font-weight: bold;
  color: #00796b;
  margin-bottom: 12px;
  text-align: center;
}

.weather-info-row {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 8px;
}

.weather-icon {
  font-size: 24px;
}

.weather-label {
  font-size: 12px;
  color: #666;
}

.weather-value {
  font-size: 16px;
  font-weight: 600;
  color: #00796b;
}

.weather-wind {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid rgba(0, 121, 107, 0.2);
  text-align: center;
  color: #00796b;
  font-size: 14px;
}

/* 回到顶部按钮 */
.back-top-button {
  width: 50px;
  height: 50px;
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  color: white;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 24px;
  font-weight: bold;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
  cursor: pointer;
  transition: all 0.3s ease;
}

.back-top-button:hover {
  transform: scale(1.1);
  box-shadow: 0 6px 16px rgba(0, 0, 0, 0.4);
}

/* 酒店卡片样式 */
.hotel-card {
  background: linear-gradient(135deg, #e3f2fd 0%, #bbdefb 100%);
  border: none !important;
}

.hotel-card :deep(.ant-card-head) {
  background: linear-gradient(135deg, #1976d2 0%, #1565c0 100%);
}

.hotel-title {
  color: white !important;
  font-weight: 600;
}

/* 顶部信息区布局 */
.top-info-section {
  display: flex;
  gap: 20px;
  margin-bottom: 20px;
}

.left-info {
  flex: 0 0 400px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.right-map {
  flex: 1;
}

/* 行程概览卡片 */
.overview-card {
  height: fit-content;
}

.planning-card {
  height: fit-content;
}

.planning-summary {
  display: flex;
  gap: 16px;
  margin: 12px 0;
  color: #555;
  font-size: 13px;
}

.knowledge-summary {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 8px 0 12px;
  color: #475569;
  font-size: 13px;
}

.knowledge-badge {
  margin-inline-start: 8px;
}

.knowledge-inline-detail {
  margin-top: 8px;
}

.knowledge-run-detail {
  margin-bottom: 12px;
}

.knowledge-evidence {
  line-height: 1.6;
  overflow-wrap: anywhere;
}

.knowledge-evidence a {
  font-size: 12px;
}

.source-ref,
.source-error {
  margin-left: 8px;
  color: #888;
  font-size: 12px;
}

.source-error {
  color: #cf1322;
}

.overview-content {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.info-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.info-label {
  font-size: 14px;
  font-weight: 600;
  color: #666;
}

.info-value {
  font-size: 15px;
  color: #333;
  line-height: 1.6;
}

/* 地图卡片 */
.map-card {
  height: 100%;
  min-height: 500px;
}
.page-state { display: block; margin: 80px auto; }
.share-panel { text-align: center; overflow-wrap: anywhere; }
.share-qr { width: min(260px, 100%); height: auto; }
.share-url { margin: 14px 0; color: #666; }
.share-tip { margin-top: 14px; color: #888; }

.map-state {
  min-height: 440px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.map-alert {
  margin: 12px;
}

.map-card :deep(.ant-card-body) {
  height: calc(100% - 57px);
  padding: 0;
}

/* 每日行程卡片 */
.days-card {
  margin-top: 20px;
}

.day-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  width: 100%;
}

.day-title {
  font-size: 18px;
  font-weight: 600;
  color: #333;
}

.day-date {
  font-size: 14px;
  color: #999;
}

.day-info {
  margin-bottom: 20px;
  padding: 16px;
  background: linear-gradient(135deg, #f5f7fa 0%, #ffffff 100%);
  border-radius: 8px;
  border: 1px solid #e8e8e8;
}

.info-row {
  display: flex;
  gap: 12px;
  margin-bottom: 8px;
}

.info-row:last-child {
  margin-bottom: 0;
}

.info-row .label {
  font-weight: 600;
  color: #666;
  min-width: 100px;
}

.info-row .value {
  color: #333;
  flex: 1;
  min-width: 0;
  overflow-wrap: anywhere;
}

.attraction-edit-form {
  display: grid;
  gap: 14px;
  margin-top: 14px;
}

.edit-field {
  display: grid;
  gap: 7px;
  min-width: 0;
}

.edit-field > span {
  color: #475569;
  font-size: 13px;
  font-weight: 600;
}

.edit-field :deep(.ant-input),
.edit-field :deep(.ant-input-number),
.edit-field :deep(.ant-input-affix-wrapper) {
  width: 100%;
  border-radius: 10px;
}

.edit-field :deep(.ant-input-number-input) {
  min-height: 42px;
}

/* 卡片样式优化 */
:deep(.ant-card) {
  border-radius: 12px;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.08);
  margin-bottom: 20px;
  transition: all 0.3s ease;
  animation: fadeInUp 0.6s ease-out;
}

:deep(.ant-card:hover) {
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.12);
}

:deep(.ant-card-head) {
  background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
  color: white !important;
  border-radius: 12px 12px 0 0;
  font-weight: 600;
}

:deep(.ant-card-head-title) {
  color: white !important;
  font-size: 18px;
}

:deep(.ant-card-head-title span) {
  color: white !important;
}

/* Collapse样式 */
:deep(.ant-collapse) {
  border: none;
  background: transparent;
}

:deep(.ant-collapse-item) {
  margin-bottom: 16px;
  border: 1px solid #e8e8e8;
  border-radius: 12px;
  overflow: hidden;
}

:deep(.ant-collapse-header) {
  background: linear-gradient(135deg, #f5f7fa 0%, #ffffff 100%);
  padding: 16px 20px !important;
  font-weight: 600;
}

:deep(.ant-collapse-content) {
  border-top: 1px solid #e8e8e8;
}

:deep(.ant-collapse-content-box) {
  padding: 20px;
}

/* 统计卡片样式 */
:deep(.ant-statistic-title) {
  font-size: 14px;
  color: #666;
  margin-bottom: 8px;
}

:deep(.ant-statistic-content) {
  font-size: 24px;
  font-weight: 600;
  color: #1890ff;
}

/* 景点卡片样式 */
:deep(.ant-list-item) {
  transition: all 0.3s ease;
}

:deep(.ant-list-item:hover) {
  transform: scale(1.02);
}

/* 动画 */
@keyframes fadeInDown {
  from {
    opacity: 0;
    transform: translateY(-20px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@keyframes fadeInUp {
  from {
    opacity: 0;
    transform: translateY(20px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

/* 响应式设计 */
@media (max-width: 768px) {
  .result-container {
    padding: 16px 8px;
  }

  .page-header {
    flex-direction: column;
    align-items: stretch;
    gap: 12px;
  }
  .page-header :deep(.ant-space) { display: flex; flex-wrap: wrap; gap: 8px !important; }
  .page-header :deep(.ant-btn) { min-height: 44px; flex: 1 1 auto; }
  .content-wrapper { display: block; }
  .side-nav { display: none; }
  .top-info-section { display: block; }
  .left-info, .right-map { width: 100%; min-width: 0; }
  .left-info { flex-basis: auto; margin-bottom: 16px; }
  :deep(.ant-card-body) { padding: 14px; }
  :deep(.ant-collapse-header), :deep(.ant-collapse-content-box) { padding: 14px !important; }
  :deep(.ant-table-wrapper) { overflow-x: auto; }
  .map-container { height: 360px !important; }
  .days-card :deep(.ant-card-body) { padding: 10px; }
  .days-card :deep(.ant-list-item) { padding: 0 0 14px; }
  .attraction-card { width: 100%; margin-bottom: 0; }
  .attraction-card :deep(.ant-card-head-wrapper) {
    align-items: flex-start;
    flex-wrap: wrap;
    gap: 8px;
  }
  .attraction-card :deep(.ant-card-head-title) {
    min-width: 0;
    white-space: normal;
  }
  .attraction-card :deep(.ant-card-extra) { margin-inline-start: 0; }
  .info-row {
    flex-direction: column;
    gap: 3px;
    margin-bottom: 12px;
  }
  .info-row .label { min-width: 0; }
  .day-header {
    align-items: flex-start;
    flex-direction: column;
    gap: 3px;
  }
  .edit-field :deep(.ant-input),
  .edit-field :deep(.ant-input-number),
  .edit-field :deep(textarea.ant-input) {
    font-size: 16px;
  }
}

@media (max-width: 390px) {
  .result-container { padding-inline: 4px; }
  .page-header { margin-bottom: 16px; }
  :deep(.ant-collapse-content-box) { padding: 8px !important; }
  .days-card :deep(.ant-card-body) { padding: 8px; }
  :deep(.ant-card-head-title) { font-size: 16px; white-space: normal; }
  .map-container { height: 300px !important; }
  .attraction-card :deep(.ant-card-body) { padding: 12px; }
  .attraction-card :deep(.ant-card-extra) { width: 100%; }
  .attraction-card :deep(.ant-card-extra .ant-space) {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    width: 100%;
  }
  .attraction-card :deep(.ant-card-extra .ant-btn) {
    min-height: 40px;
    width: 100%;
  }
}

/* 行旅计划：结果页视觉与桌面/移动响应式 */
.result-container { width: min(1280px, 100%); margin: 0 auto; padding: 4px 0 42px; background: transparent; }
.page-header {
  margin: 0 auto 22px; padding: 14px 16px;
  border: 1px solid rgba(128,111,89,.18); border-radius: 16px;
  background: rgba(255,253,248,.84); box-shadow: 0 8px 24px rgba(49,61,54,.05); animation: none;
}
.page-header :deep(.ant-space) { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px !important; }
.page-header :deep(.ant-btn) { border-radius: 10px; box-shadow: none; }
.back-button { color: var(--journey-green-dark); border-color: var(--journey-sand); background: transparent; }
.content-wrapper { max-width: none; gap: 22px; align-items: flex-start; }
.side-nav { width: 218px; }
.side-nav :deep(.ant-affix) { width: 218px !important; }
.side-nav :deep(.ant-menu) {
  padding: 8px; border: 1px solid rgba(128,111,89,.18); border-inline-end: 1px solid rgba(128,111,89,.18) !important;
  border-radius: 16px; background: rgba(255,253,248,.82); box-shadow: none;
}
.side-nav :deep(.ant-menu-item), .side-nav :deep(.ant-menu-submenu-title) { min-height: 42px; border-radius: 10px; color: #59635e; }
.side-nav :deep(.ant-menu-item-selected) { color: #fff !important; background: var(--journey-green) !important; }
.side-nav :deep(.ant-menu-item:hover), .side-nav :deep(.ant-menu-submenu-title:hover) { color: var(--journey-green-dark) !important; background: rgba(63,102,90,.07) !important; }
.main-content { max-width: calc(100% - 240px); }
.main-content { display: flex; flex-direction: column; }
.trip-hero {
  width: 100%; order: 0; padding: clamp(22px, 3vw, 36px);
  border: 1px solid rgba(128,111,89,.18); border-radius: 18px;
  background: rgba(255,253,248,.9);
}
.trip-hero-eyebrow { margin: 0 0 10px; color: var(--journey-terracotta); font-size: 11px; font-weight: 750; letter-spacing: .16em; }
.trip-hero h1 { margin: 0; color: var(--journey-ink); font: 700 clamp(29px, 3.5vw, 46px)/1.2 var(--journey-serif); }
.trip-hero-dates { margin: 12px 0 0; color: var(--journey-muted); font-size: 15px; }
.trip-hero-facts { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 20px; }
.trip-hero-facts span { padding: 8px 12px; border: 1px solid var(--journey-sand); border-radius: 999px; color: var(--journey-green-dark); font-size: 13px; }
.main-content :deep(.ant-card) {
  border: 1px solid rgba(128,111,89,.18) !important; border-radius: 16px !important;
  background: rgba(255,253,248,.88) !important; box-shadow: none !important;
  animation: none; transition: none;
}
.main-content :deep(.ant-card:hover) { box-shadow: none !important; }
.main-content :deep(.ant-card-head) { min-height: 54px; background: rgba(63,102,90,.07) !important; color: var(--journey-ink) !important; border-bottom-color: rgba(128,111,89,.16); }
.main-content :deep(.ant-card-head-title), .main-content :deep(.ant-card-head-title span) { color: var(--journey-ink) !important; font-family: var(--journey-serif); font-size: 19px; font-weight: 700; }
.top-info-section { width: 100%; order: 2; display: grid; grid-template-columns: minmax(280px, .82fr) minmax(0, 1.35fr); gap: 18px; margin-top: 18px; }
.left-info { width: auto; min-width: 0; flex-basis: auto; gap: 16px; }
.right-map { min-width: 0; }
.overview-card, .planning-card, .map-card, .days-card { overflow: hidden; }
.map-card { min-height: 520px; }
.weather-card, .hotel-card { background: rgba(255,253,248,.92) !important; border: 1px solid rgba(128,111,89,.18) !important; }
.weather-card:hover { transform: none; box-shadow: none; }
.weather-date, .weather-value, .weather-wind { color: var(--journey-green-dark); }
.hotel-card :deep(.ant-card-head) { background: rgba(63,102,90,.08) !important; }
.hotel-title { color: var(--journey-ink) !important; font-family: var(--journey-serif); }
.days-card { width: 100%; order: 1; margin-top: 18px; }
.weather-detail { width: 100%; order: 3; margin-top: 18px; }
.secondary-detail { min-width: 0; border: 1px solid rgba(128,111,89,.18); border-radius: 14px; background: rgba(255,253,248,.72); }
.secondary-detail > summary { min-height: 52px; padding: 13px 16px; display: flex; align-items: center; justify-content: space-between; gap: 12px; color: var(--journey-ink); cursor: pointer; font: 700 16px/1.4 var(--journey-serif); }
.secondary-detail > summary span { color: var(--journey-muted); font: 400 12px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
.secondary-detail[open] > summary { border-bottom: 1px solid rgba(128,111,89,.14); }
.secondary-detail > .ant-card { border: 0 !important; background: transparent !important; }
.days-card :deep(.ant-collapse) { border: 0; background: transparent; }
.days-card :deep(.ant-collapse-item) { margin-bottom: 12px; border: 1px solid rgba(128,111,89,.18); border-radius: 14px !important; overflow: hidden; background: rgba(255,255,255,.42); }
.days-card :deep(.ant-collapse-header) { min-height: 58px; align-items: center !important; }
.days-card :deep(.ant-collapse-header) { background: rgba(63,102,90,.04) !important; }
.day-title { color: var(--journey-terracotta); font: 700 18px/1 var(--journey-serif); }
.day-date { color: var(--journey-muted); }
.attraction-card { height: 100%; }
.attraction-card :deep(.ant-card-head) { background: rgba(199,119,74,.06) !important; }
.back-top-button { background: var(--journey-green); box-shadow: 0 8px 18px rgba(41,72,63,.18); }

@media (max-width: 1020px) {
  .side-nav { display: none; }
  .main-content { max-width: 100%; }
  .top-info-section { display: grid; grid-template-columns: 1fr; }
  .map-card { min-height: 430px; }
}
@media (max-width: 600px) {
  .result-container { padding-inline: 0; }
  .page-header { padding: 12px; border-radius: 14px; align-items: stretch; }
  .back-button { width: 100%; min-height: 44px; }
  .page-header :deep(.ant-space) { width: 100%; justify-content: stretch; }
  .page-header :deep(.ant-space-item) { flex: 1 1 calc(50% - 6px); }
  .page-header :deep(.ant-btn) { width: 100%; min-height: 44px; height: auto; white-space: normal; line-height: 1.3; }
  .main-content :deep(.ant-card-body) { padding: 14px; }
  .map-card { min-height: 350px; }
  .trip-hero { padding: 22px 16px; }
  .trip-hero-facts span { font-size: 12px; }
}
</style>

