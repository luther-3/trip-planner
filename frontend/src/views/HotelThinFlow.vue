<template>
  <main class="thin-flow-page" data-testid="hotel-thin-flow">
    <header class="flow-header">
      <div>
        <p class="eyebrow">酒店计划</p>
        <h1>为这次行程选一处住处</h1>
        <p v-if="flow" class="subtle">
          {{ flow.skeleton.city }} · {{ flow.skeleton.start_date }} 至 {{ flow.skeleton.end_date }}
        </p>
      </div>
      <button
        class="secondary-action"
        type="button"
        data-testid="hotel-thin-refresh"
        :disabled="loading || refreshing"
        @click="load"
      >
        {{ refreshing ? '正在刷新…' : '刷新' }}
      </button>
    </header>

    <p v-if="loading" class="page-state" data-testid="hotel-thin-loading">正在读取酒店流程…</p>
    <section v-else-if="!flow" class="page-state error-state" data-testid="hotel-thin-load-error">
      <p role="alert">{{ error || '暂时无法读取酒店流程' }}</p>
      <button class="primary-action" type="button" data-testid="hotel-thin-retry-load" @click="load">
        重新读取
      </button>
    </section>

    <template v-else>
      <p v-if="actionError" class="action-error" role="alert" data-testid="hotel-thin-action-error">
        {{ actionError }}
      </p>
      <p v-if="actionNotice" class="success-copy" role="status" data-testid="hotel-thin-action-notice">
        {{ actionNotice }}
      </p>

      <ol class="stage-list" data-testid="hotel-thin-stage-list">
        <li
          v-for="(item, index) in stages"
          :key="item.key"
          class="stage-item"
          :class="stageClass(index)"
          :data-testid="`hotel-thin-stage-${item.key}`"
          :aria-current="index === currentStageIndex ? 'step' : undefined"
        >
          <span class="stage-number">{{ index + 1 }}</span>
          <span>{{ item.label }}</span>
        </li>
      </ol>

      <div v-if="flow.stale" class="notice warning" data-testid="hotel-thin-stale">
        这份酒店流程对应的行程已经更新，请返回当前行程后重新开始。
      </div>

      <section class="flow-card" data-testid="hotel-thin-skeleton">
        <div class="section-heading">
          <div>
            <p class="eyebrow">第一步</p>
            <h2>先看看行程重点</h2>
          </div>
          <span class="count-badge">{{ flow.skeleton.day_count }} 天</span>
        </div>
        <p class="subtle">
          已锁定 {{ flow.skeleton.attraction_count }} 个必去地点，酒店候选会按这份行程的交通方式比较。
        </p>
        <ul class="attraction-list">
          <li v-for="attraction in flow.skeleton.must_attractions" :key="`${attraction.day_index}-${attraction.name}`">
            <span>第 {{ attraction.day_index + 1 }} 天</span>
            <strong>{{ attraction.name }}</strong>
            <small>{{ attraction.address }}</small>
          </li>
        </ul>
      </section>

      <section class="flow-card" data-testid="hotel-thin-area-step">
        <div class="section-heading">
          <div>
            <p class="eyebrow">第二步</p>
            <h2>选择住宿区域</h2>
          </div>
          <span v-if="flow.selected_area" class="success-label">已选择</span>
        </div>
        <p class="subtle">下面的建议只依据行程中的交通事实，价格倾向仅作参考。</p>
        <p
          v-if="flow.area_discovery_summary?.selection_warning || flow.area_discovery_summary?.route_partial"
          class="subtle warning-text"
        >
          区域证据不完整：{{ flow.area_discovery_summary?.selection_warning || '部分景点路线暂时未知，已保留可核查结果。' }}
        </p>
        <p v-if="flow.area_discovery_error" class="subtle warning-text" role="alert">
          区域发现未完成：{{ flow.area_discovery_error.message || flow.area_discovery_error.code || '请稍后重试。' }}
        </p>
        <div
          v-if="areaDiscoveryActive"
          class="area-discovery-pending"
          data-testid="hotel-thin-area-discovering"
          role="status"
          aria-live="polite"
        >
          <span class="loading-spinner" data-testid="hotel-thin-area-spinner" aria-hidden="true"></span>
          <span>正在核查区域，通常需要1-2分钟</span>
        </div>
        <p
          v-else-if="!flow.recommended_areas.length"
          class="empty-state area-empty-state"
          data-testid="hotel-thin-area-empty"
        >暂时没有可用的区域建议。</p>
        <div v-else class="area-grid">
          <article
            v-for="area in flow.recommended_areas"
            :key="area.id"
            class="area-card"
            :class="{ selected: isAreaSelected(area.id) }"
            :data-testid="`hotel-thin-area-card-${area.id}`"
          >
            <div class="card-title-row">
              <div>
                <span class="tag">{{ area.title }}</span>
                <h3>{{ area.name }}</h3>
              </div>
              <span v-if="isAreaSelected(area.id)" class="success-label">当前选择</span>
            </div>
            <p>{{ area.explanation }}</p>
            <dl class="facts">
              <div v-if="area.metrics.total_transit_seconds != null">
                <dt>总通勤</dt>
                <dd>{{ formatDuration(area.metrics.total_transit_seconds) }}</dd>
              </div>
              <div v-if="area.metrics.worst_leg_seconds != null">
                <dt>最长一段</dt>
                <dd>{{ formatDuration(area.metrics.worst_leg_seconds) }}</dd>
              </div>
              <div v-if="area.metrics.transfer_count != null">
                <dt>预计换乘</dt>
                <dd>{{ area.metrics.transfer_count }} 次</dd>
              </div>
              <div v-if="area.metrics.metro_walk_meters != null">
                <dt>地铁步行</dt>
                <dd>{{ area.metrics.metro_walk_meters }}m</dd>
              </div>
              <div v-if="area.metrics.city_core_transit_seconds != null">
                <dt>到城市核心</dt>
                <dd>{{ formatDuration(area.metrics.city_core_transit_seconds) }}</dd>
              </div>
              <div v-if="area.metrics.distance_to_city_core_meters != null">
                <dt>距城市核心</dt>
                <dd>{{ formatDistance(area.metrics.distance_to_city_core_meters) }}</dd>
              </div>
              <div v-if="area.metrics.distance_to_attraction_centroid_meters != null">
                <dt>距景点重心</dt>
                <dd>{{ formatDistance(area.metrics.distance_to_attraction_centroid_meters) }}</dd>
              </div>
            </dl>
            <p v-if="area.metrics.benefit_attractions?.length" class="subtle">
              附近行程点：{{ area.metrics.benefit_attractions.join('、') }}
            </p>
            <p v-if="area.metrics.relative_to_central && area.strategy_kind !== 'central_convenience'" class="subtle">
              相对中心方案：{{ relativeCommute(area.metrics.relative_to_central) }}
            </p>
            <p v-if="area.metrics.commercial_evidence" class="subtle">
              商业配套证据：商业 {{ area.metrics.commercial_evidence.commercial_count }} · 餐饮 {{ area.metrics.commercial_evidence.dining_count }} · 酒店 {{ area.metrics.commercial_evidence.hotel_count }} 个
              <span v-if="area.metrics.commercial_evidence.poi_names?.length">（高德：{{ area.metrics.commercial_evidence.poi_names.join('、') }}）</span>
              <span v-if="area.metrics.commercial_evidence.hotel_fallback_used">（酒店供给为同范围补查）</span>
            </p>
            <p v-if="area.metrics.anchor_coverage?.unknown_names?.length" class="subtle warning-text">
              未知路线：{{ area.metrics.anchor_coverage.unknown_names.join('、') }}
            </p>
            <button
              class="primary-action"
              type="button"
              :data-testid="`hotel-thin-select-area-${area.id}`"
              :disabled="flow.stale || !!flow.batch || areaBusy"
              @click="selectArea(area.id)"
            >
              {{ isAreaSelected(area.id) ? '保持这个区域' : '选择这个区域' }}
            </button>
          </article>
        </div>
      </section>

      <section class="flow-card" data-testid="hotel-thin-upload-step">
        <div class="section-heading">
          <div>
            <p class="eyebrow">第三步</p>
            <h2>上传酒店列表截图</h2>
          </div>
          <span v-if="flow.batch" class="success-label">已收到</span>
        </div>
        <template v-if="flow.batch">
          <p>
            列表已经收到，我们会整理其中的酒店名称。完成后页面会自动更新下一步。
          </p>
          <p class="subtle" data-testid="hotel-thin-ranking-snapshot">
            酒店排序：{{ rankingPreferenceLabel(flow.batch.ranking_preference) }}（上传后已固定）
          </p>
          <template v-if="canRetrySavedImages">
            <p class="subtle warning-text" data-testid="hotel-thin-ocr-retry-message">
              截图识别没有完成，但原图已经保存，不需要重新上传。
            </p>
            <button
              class="primary-action"
              type="button"
              data-testid="hotel-thin-retry-saved-images"
              :disabled="flow.stale || ocrRetryBusy"
              @click="retrySavedImages"
            >
              {{ ocrRetryBusy ? '正在重新识别…' : '重新处理已保存原图' }}
            </button>
          </template>
          <p v-else-if="flow.batch.failure_code" class="subtle">这次整理没有完成，可以从名称清单重新提交。</p>
        </template>
        <template v-else>
          <p class="subtle">请上传 OTA 酒店列表截图（最多 3 张），不需要填写搜索条件。</p>
          <div class="form-row">
            <label for="hotel-thin-platform">截图来源</label>
            <select id="hotel-thin-platform" v-model="sourcePlatform" data-testid="hotel-thin-platform">
              <option value="ctrip">携程</option>
              <option value="meituan">美团</option>
              <option value="fliggy">飞猪</option>
            </select>
          </div>
          <div class="form-row">
            <label for="hotel-thin-ranking-preference">酒店排序偏好</label>
            <select id="hotel-thin-ranking-preference" v-model="rankingPreference" data-testid="hotel-thin-ranking-preference">
              <option value="balanced">均衡（推荐）</option>
              <option value="central_convenience">通勤优先</option>
              <option value="value_potential">低价优先</option>
            </select>
          </div>
          <p class="subtle" data-testid="hotel-thin-ranking-help">
            住宿区域说明住在哪片；这里单独决定酒店排序，上传后固定。{{ rankingPreferenceDescription }}
          </p>
          <label class="file-picker" for="hotel-thin-files">
            <span>选择截图</span>
            <input
              id="hotel-thin-files"
              ref="uploadInput"
              type="file"
              accept="image/*"
              multiple
              data-testid="hotel-thin-upload-files"
              @change="chooseFiles"
            />
          </label>
          <p v-if="selectedFiles.length" class="subtle" data-testid="hotel-thin-selected-files">
            已选择 {{ selectedFiles.length }} 张截图：{{ selectedFiles.map(file => file.name).join('、') }}
          </p>
          <button
            class="primary-action"
            type="button"
            data-testid="hotel-thin-upload-submit"
            :disabled="flow.stale || !flow.selected_area || !selectedFiles.length || uploadBusy"
            @click="uploadImages"
          >
            {{ uploadBusy ? '正在上传…' : '上传并继续' }}
          </button>
          <p v-if="!flow.selected_area" class="subtle">请先选择住宿区域。</p>
        </template>
      </section>

      <section v-if="flow.batch" class="flow-card" data-testid="hotel-thin-names-step">
        <div class="section-heading">
          <div>
            <p class="eyebrow">第四步</p>
            <h2>{{ canEditNames ? '确认酒店名称' : (['error', 'incomplete', 'cancelled'].includes(nameOcrStatus) ? '截图整理未完成' : '正在整理酒店名称') }}</h2>
          </div>
          <span v-if="flow.name_confirmation.confirmed" class="success-label">已确认</span>
        </div>
        <p v-if="canEditNames" class="subtle">这里只确认名称和原始顺序，其他信息会在下一步自动核对。</p>
        <div
          v-if="isNameOcrActive"
          class="area-discovery-pending"
          data-testid="hotel-thin-ocr-progress"
          role="status"
          aria-live="polite"
        >
          <span class="loading-spinner" aria-hidden="true"></span>
          <span>
            正在识别截图中的酒店名称<span v-if="flow.batch.processing_progress">：已完成 {{ flow.batch.processing_progress.completed }} / {{ flow.batch.processing_progress.total }} 项，还有 {{ flow.batch.processing_progress.pending }} 项待处理</span>；完成前暂不能编辑或确认。
          </span>
        </div>
        <p v-else-if="nameOcrStatus === 'partial'" class="subtle warning-text" data-testid="hotel-thin-ocr-partial" role="status">
          <span v-if="flow.batch.processing_progress?.failed">有 {{ flow.batch.processing_progress.failed }} 项截图内容未能识别；</span>
          <template v-if="flow.names.length">以下只包含已识别的名称，请核对后再确认。</template>
          <template v-else>部分截图内容未识别。你可以手动添加名称，或重新处理已保存的原图。</template>
        </p>
        <p v-else-if="nameOcrStatus === 'completed' && !flow.names.length" class="subtle warning-text" data-testid="hotel-thin-ocr-no-names" role="status">
          截图整理已完成，但没有识别到酒店名称。你可以手动添加。
        </p>
        <p v-else-if="['error', 'incomplete', 'cancelled'].includes(nameOcrStatus)" class="subtle warning-text" data-testid="hotel-thin-ocr-failed" role="status">
          <template v-if="nameOcrStatus === 'incomplete'">截图整理任务已结束，但仍有截图内容未处理。暂时不能编辑或确认，请刷新查看状态。</template>
          <template v-else>截图整理任务已停止，暂时不能编辑或确认。请刷新查看最新状态；如果仍未恢复，请稍后再试。</template>
        </p>
        <p v-else-if="nameOcrStatus === 'unknown'" class="subtle warning-text" data-testid="hotel-thin-ocr-unknown" role="status">
          暂时无法确认截图整理是否完成，请刷新查看进度。
        </p>
        <div v-if="canEditNames && draftNames.length" class="name-list">
          <div v-for="(_, index) in draftNames" :key="index" class="name-row">
            <label :for="`hotel-thin-name-${index}`">{{ index + 1 }}</label>
            <input
              :id="`hotel-thin-name-${index}`"
              v-model="draftNames[index]"
              type="text"
              maxlength="300"
              :data-testid="`hotel-thin-name-${index}`"
              @input="namesDirty = true"
            />
            <button
              class="icon-action"
              type="button"
              :data-testid="`hotel-thin-delete-name-${index}`"
              @click="removeName(index)"
            >
              删除
            </button>
          </div>
        </div>
        <div v-if="canEditNames" class="button-row">
          <button class="secondary-action" type="button" data-testid="hotel-thin-add-name" @click="addName">
            添加名称
          </button>
          <button
            class="primary-action"
            type="button"
            data-testid="hotel-thin-save-names"
            :disabled="flow.stale || !namesDirty || namesBusy"
            @click="saveNames"
          >
            {{ namesBusy ? '正在保存…' : '保存名称' }}
          </button>
        </div>
        <button
          v-if="canEditNames && !flow.name_confirmation.confirmed"
          class="primary-action full-width"
          type="button"
          data-testid="hotel-thin-confirm-names"
          :disabled="flow.stale || namesDirty || !canConfirmNames || namesBusy"
          @click="confirmNames"
        >
          {{ namesBusy ? '正在提交…' : '确认名称并继续' }}
        </button>
        <template v-else-if="canEditNames && (flow.stage === 'enrichment_failed' || (flow.shortlist && flow.shortlist.candidates.length < 3))">
          <p v-if="flow.shortlist && flow.shortlist.candidates.length < 3" class="action-error" data-testid="hotel-thin-enrichment-shortage">
            当前仅有 {{ flow.shortlist.candidates.length }} 家候选，系统可以重新核查全部已确认名称。
          </p>
          <p v-else class="action-error" data-testid="hotel-thin-enrichment-failed">
            暂时没有找到可核对的候选，请检查名称后保存；确认无误后可以重新整理。
          </p>
          <button
            v-if="flow.name_confirmation.confirmed"
            class="primary-action"
            type="button"
            data-testid="hotel-thin-retry-enrichment"
            :disabled="namesBusy || flow.stale"
            @click="retryEnrichment"
          >
            <span v-if="flow.shortlist && flow.shortlist.candidates.length < 3" data-testid="hotel-thin-retry-all-names">
              {{ namesBusy ? '正在重新核查…' : '重新核查全部名称' }}
            </span>
            <span v-else>{{ namesBusy ? '正在重试…' : '重新整理候选' }}</span>
          </button>
        </template>
        <p v-else-if="canEditNames" class="success-copy">名称已确认，正在准备候选酒店。</p>
      </section>

      <section
        v-if="flow.enrichment_funnel && !flow.shortlist"
        class="flow-card funnel-card"
        data-testid="hotel-thin-enrichment-funnel"
      >
        <h2>本次核查漏斗</h2>
        <p class="subtle">当前没有达到可发布的短名单，下面保留每一阶段的真实结果。</p>
        <p>名称 {{ flow.enrichment_funnel.confirmed_names }} → 解析输入 {{ flow.enrichment_funnel.resolve_input }} → 唯一物业 {{ flow.enrichment_funnel.unique_properties }} → 预筛 {{ flow.enrichment_funnel.prescreen_attempted }} → 通过硬门 {{ flow.enrichment_funnel.eligible }} → 入选 {{ flow.enrichment_funnel.selected }}</p>
        <ul v-if="flow.enrichment_funnel.reasons.length" class="reason-list">
          <li v-for="reason in flow.enrichment_funnel.reasons" :key="reason.code">{{ reason.code }}：{{ reason.count }}</li>
        </ul>
      </section>

      <section v-if="flow.shortlist" class="flow-card" data-testid="hotel-thin-candidates-step">
        <div class="section-heading">
          <div>
            <p class="eyebrow">第五步</p>
            <h2>比较候选酒店</h2>
          </div>
          <span class="count-badge">{{ flow.shortlist.candidates.length }} 家</span>
        </div>
        <p class="subtle">候选最多 5 家，卡片中的数字是已核对事实；“待核实”不会被当成结论。</p>
        <p class="subtle" data-testid="hotel-thin-shortlist-ranking">
          酒店排序：{{ rankingPreferenceLabel(flow.shortlist.ranking_preference ?? flow.batch?.ranking_preference) }}
        </p>
        <div class="candidate-list">
          <article
            v-for="candidate in flow.shortlist.candidates"
            :key="candidate.selection_token"
            class="candidate-card"
            :class="{ selected: selectedToken === candidate.selection_token }"
            :data-testid="`hotel-thin-candidate-${candidate.position}`"
          >
            <div class="card-title-row">
              <div>
                <span class="candidate-position">候选 {{ candidate.position }}</span>
                <h3>{{ candidate.name }}</h3>
              </div>
              <span v-if="selectedToken === candidate.selection_token" class="success-label">已选</span>
            </div>
            <dl class="facts candidate-facts">
              <div>
                <dt>往返通勤</dt>
                <dd>{{ formatDuration(candidate.metrics.total_commute_seconds) }}</dd>
              </div>
              <div>
                <dt>最长一天</dt>
                <dd>{{ formatDuration(candidate.metrics.worst_day_seconds) }}</dd>
              </div>
              <div>
                <dt>最近地铁</dt>
                <dd>{{ formatMeters(candidate.metrics.metro_walk_meters) }}</dd>
              </div>
              <div>
                <dt>列表起价</dt>
                <dd>{{ formatMoney(candidate.metrics.list_starting_price_minor) }}</dd>
              </div>
              <div>
                <dt>开业年份</dt>
                <dd>{{ candidate.metrics.opening_year ?? '待核实' }}</dd>
              </div>
            </dl>
            <p v-if="candidate.metrics.maturity_risk === true" class="subtle">开业时间较近，入住体验仍需留意。</p>
            <ul v-if="candidate.reasons.length" class="reason-list">
              <li v-for="reason in candidate.reasons" :key="reason">{{ reason }}</li>
            </ul>
            <button
              class="secondary-action full-width"
              type="button"
              :data-testid="`hotel-thin-choose-candidate-${candidate.position}`"
              @click="selectedToken = candidate.selection_token"
            >
              {{ selectedToken === candidate.selection_token ? '已选择这家' : '选择这家酒店' }}
            </button>
          </article>
        </div>
        <div
          v-if="flow.shortlist.funnel && flow.shortlist.funnel.selected < 3"
          class="funnel-card"
          data-testid="hotel-thin-shortlist-funnel"
        >
          <strong>短名单不足 3 家，保留逐阶段原因</strong>
          <p>名称 {{ flow.shortlist.funnel.confirmed_names }} → 解析输入 {{ flow.shortlist.funnel.resolve_input }} → 唯一物业 {{ flow.shortlist.funnel.unique_properties }} → 预筛 {{ flow.shortlist.funnel.prescreen_attempted }} → 通过硬门 {{ flow.shortlist.funnel.eligible }} → 入选 {{ flow.shortlist.funnel.selected }}</p>
          <ul v-if="flow.shortlist.funnel.reasons.length" class="reason-list">
            <li v-for="reason in flow.shortlist.funnel.reasons" :key="reason.code">{{ reason.code }}：{{ reason.count }}</li>
          </ul>
        </div>
      </section>

      <section v-if="flow.shortlist || flow.final_selection" class="flow-card" data-testid="hotel-thin-final-step">
        <div class="section-heading">
          <div>
            <p class="eyebrow">第六步</p>
            <h2>生成最终行程</h2>
          </div>
          <span v-if="finalStageLabel" class="success-label">{{ finalStageLabel }}</span>
        </div>
        <template v-if="flow.stage === 'finalization_waiting' || flow.stage === 'finalization_processing'">
          <p data-testid="hotel-thin-final-waiting" role="status" aria-live="polite">已收到你的选择，正在生成行程，请稍候。</p>
          <p class="subtle">离开页面后再回来也会从当前进度继续。</p>
        </template>
        <template v-else-if="flow.stage === 'finalization_failed'">
          <p class="action-error" data-testid="hotel-thin-final-failed">这次行程生成没有完成，可以再次尝试。</p>
          <button
            class="primary-action"
            type="button"
            data-testid="hotel-thin-retry-final"
            :disabled="finalBusy || flow.stale"
            @click="retryFinal"
          >
            {{ finalBusy ? '正在重试…' : '重新生成行程' }}
          </button>
        </template>
        <template v-else-if="flow.stage === 'completed'">
          <p data-testid="hotel-thin-completed" role="status" aria-live="polite">行程已经生成完成。</p>
          <p
            v-if="flow.meal_completion?.status === 'pending'"
            class="subtle"
            data-testid="hotel-thin-meals-pending"
          >酒店行程已完成，餐食候选正在补齐，完成后会生成新的行程版本。</p>
          <p
            v-else-if="flow.meal_completion?.status === 'ready'"
            class="success-copy"
            data-testid="hotel-thin-meals-ready"
          >酒店与餐食候选均已写入完整行程。</p>
          <p
            v-else-if="flow.meal_completion?.status === 'failed'"
            class="action-error"
            data-testid="hotel-thin-meals-failed"
          >酒店行程已保存，但餐食补齐任务未能启动或处理失败；可以只重试餐食，不会重新生成酒店行程。</p>
          <p
            v-else-if="flow.meal_completion?.status === 'disabled'"
            class="action-error"
            data-testid="hotel-thin-meals-disabled"
          >酒店行程已保存，但当前配置未启用餐食补齐；这不影响查看或使用已保存的行程。</p>
          <p
            v-else-if="flow.meal_completion?.status === 'unavailable'"
            class="action-error"
            data-testid="hotel-thin-meals-unavailable"
          >酒店行程已保存，但餐食补齐暂不可用；可以稍后单独重试餐食。</p>
          <p
            v-else-if="flow.meal_completion?.status === 'stale'"
            class="action-error"
            data-testid="hotel-thin-meals-stale"
          >酒店行程已保存，但餐食任务对应的行程版本已变化；请查看当前行程后再单独补齐餐食。</p>
          <p
            v-else-if="['absent', 'partial'].includes(flow.meal_completion?.status || '')"
            class="action-error"
            data-testid="hotel-thin-meals-incomplete"
          >酒店行程已完成，但部分餐次还不足2个候选；可以继续查看行程，也可以单独补齐餐食。</p>
          <button
            v-if="['absent', 'partial', 'failed', 'stale', 'unavailable'].includes(flow.meal_completion?.status || '')"
            class="secondary-action"
            type="button"
            data-testid="hotel-thin-retry-meals"
            :disabled="mealBusy"
            @click="retryMeals"
          >{{ mealBusy ? '正在启动餐食任务…' : '仅补齐餐食候选' }}</button>
          <p v-if="flow.final_selection?.change_summary" data-testid="hotel-thin-completed-summary">
            {{ flow.final_selection.change_summary }}
          </p>
          <p v-if="flow.final_selection?.hotel_return_explanation" class="subtle" data-testid="hotel-thin-completed-explanation">
            {{ flow.final_selection.hotel_return_explanation }}
          </p>
          <router-link
            class="primary-action"
            :to="{ name: 'SavedTrip', params: { tripId: flow.trip_id } }"
            data-testid="hotel-thin-view-result"
          >
            查看完整行程
          </router-link>
        </template>
        <template v-else>
          <p class="subtle">选择一家你愿意入住的酒店，我们会把它写入这次行程。</p>
          <button
            class="primary-action full-width"
            type="button"
            data-testid="hotel-thin-final-submit"
            :disabled="!selectedToken || finalBusy || flow.stale"
            @click="submitFinal"
          >
            {{ finalBusy ? '正在提交…' : '确认酒店并生成行程' }}
          </button>
        </template>
      </section>
    </template>
  </main>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import {
  confirmHotelNames,
  editHotelNames,
  getHotelFlow,
  retryHotelListBatch,
  retryHotelMeals,
  retryHotelEnrichment,
  selectFinalHotel,
  selectHotelArea,
  uploadHotelListImages,
} from '@/services/api'
import type { HotelThinFlow, HotelThinFlowArea, HotelThinFlowRankingPreference, HotelThinSourcePlatform } from '@/types/hotels'
import { createIdempotencyKey } from '@/utils/idempotency'

const route = useRoute()
const sessionId = String(route.params.sessionId)

const flow = ref<HotelThinFlow>()
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const actionError = ref('')
const actionNotice = ref('')
const areaBusy = ref(false)
const uploadBusy = ref(false)
const ocrRetryBusy = ref(false)
const namesBusy = ref(false)
const finalBusy = ref(false)
const mealBusy = ref(false)
const selectedFiles = ref<File[]>([])
const sourcePlatform = ref<HotelThinSourcePlatform>('ctrip')
const rankingPreference = ref<HotelThinFlowRankingPreference>('balanced')
const uploadInput = ref<HTMLInputElement | null>(null)
const draftNames = ref<string[]>([])
const namesDirty = ref(false)
const selectedToken = ref('')
let pollTimer: number | undefined

const areaDiscoveryActive = computed(() => Boolean(
  flow.value &&
  !flow.value.recommended_areas.length &&
  ['queued', 'discovering'].includes(flow.value.status),
))

const canRetrySavedImages = computed(() => Boolean(
  flow.value?.batch &&
  ['partial', 'failed'].includes(flow.value.batch.status) &&
  !flow.value.name_confirmation.confirmed,
))

const nameOcrStatus = computed(() => {
  const current = flow.value
  const batch = current?.batch
  if (!current || !batch) return 'unknown'
  const progress = batch.processing_progress
  if (progress && ['error', 'incomplete', 'cancelled'].includes(progress.status)) return progress.status
  if (progress && progress.total === 0 && ['completed', 'partial', 'unknown'].includes(progress.status)) return 'unknown'
  if (progress && progress.pending > 0) return 'pending'
  if (progress && progress.active > 0) return 'started'
  if (progress && progress.status !== 'unknown') return progress.status
  if (progress?.job_status === 'leased') return 'started'
  if (['queued', 'retry_wait'].includes(progress?.job_status ?? '')) return 'pending'
  // A confirmed name list is proof that screenshot recognition had already settled.
  if (current.name_confirmation.confirmed) return 'completed'
  if (batch.status === 'received') return 'pending'
  if (batch.status === 'processing') return 'started'
  if (batch.status === 'failed') return 'error'
  if (batch.status === 'partial') return 'partial'
  if (['review_required', 'shortlist_ready', 'confirmed'].includes(batch.status) || current.names.length) return 'completed'
  return 'unknown'
})

const isNameOcrActive = computed(() => ['pending', 'started'].includes(nameOcrStatus.value))

const canEditNames = computed(() => {
  const current = flow.value
  const batch = current?.batch
  if (!current || !batch) return false
  const progress = batch.processing_progress
  if (progress && progress.total === 0) return false
  if (progress && (progress.pending > 0 || progress.active > 0)) return false
  if (['pending', 'started', 'incomplete', 'error', 'cancelled'].includes(nameOcrStatus.value)) return false
  if (['completed', 'partial'].includes(nameOcrStatus.value)) return true
  // Older details have no processing_progress; only expose their saved names
  // when the batch itself is no longer in an OCR-active or failed state.
  if (['received', 'processing', 'failed'].includes(batch.status)) return false
  return current.names.length > 0 || ['partial', 'review_required', 'shortlist_ready', 'confirmed'].includes(batch.status)
})

const hasDraftNames = computed(() => draftNames.value.some(name => name.trim().length > 0))

const canConfirmNames = computed(() => Boolean(
  canEditNames.value && hasDraftNames.value && flow.value?.names.length && !namesDirty.value,
))

const stages = [
  { key: 'skeleton', label: '行程概览' },
  { key: 'area', label: '住宿区域' },
  { key: 'upload', label: '酒店列表' },
  { key: 'names', label: '酒店名称' },
  { key: 'candidates', label: '候选酒店' },
  { key: 'final', label: '最终行程' },
] as const

const finalStageLabel = computed(() => {
  if (!flow.value) return ''
  if (flow.value.stage === 'finalization_waiting') return '等待生成'
  if (flow.value.stage === 'finalization_processing') return '正在生成'
  if (flow.value.stage === 'finalization_failed') return '需要重试'
  if (flow.value.stage === 'completed') return '已完成'
  return ''
})

const rankingPreferenceDescription = computed(() => {
  if (rankingPreference.value === 'central_convenience') return '优先减少往返通勤时间。'
  if (rankingPreference.value === 'value_potential') return '已确认的新开业信号优先，其余按同批次列表起价排序；不代表品质或可订报价。'
  return '优先比较最长一天通勤和换乘，再看总通勤。'
})

function rankingPreferenceLabel(value: HotelThinFlowRankingPreference | null | undefined) {
  if (value === 'central_convenience') return '通勤优先'
  if (value === 'value_potential') return '低价优先'
  if (value === 'balanced') return '均衡'
  return '旧版排序'
}

const currentStageIndex = computed(() => {
  if (!flow.value) return 0
  if (flow.value.final_selection || flow.value.stage.startsWith('finalization') || flow.value.stage === 'completed') return 5
  if (flow.value.shortlist || flow.value.stage === 'shortlist_ready') return 4
  if (flow.value.stage.includes('enrichment')) return 4
  if (flow.value.name_confirmation.confirmed) return 3
  if (flow.value.batch) return 3
  if (flow.value.selected_area) return 2
  return 1
})

function stageClass(index: number) {
  return {
    current: index === currentStageIndex.value,
    complete: index < currentStageIndex.value,
    upcoming: index > currentStageIndex.value,
  }
}

function isAreaSelected(areaId: string) {
  return flow.value?.selected_area?.id === areaId
}

function formatDuration(seconds: number | null | undefined) {
  if (seconds == null) return '待核实'
  const minutes = Math.round(seconds / 60)
  return minutes < 60 ? `${minutes} 分钟` : `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`
}

function formatDistance(meters: number | null | undefined) {
  if (meters == null) return '未知'
  return meters >= 1000 ? `${(meters / 1000).toFixed(1)}km` : `${Math.round(meters)}m`
}

function relativeCommute(relative: HotelThinFlowArea['metrics']['relative_to_central']) {
  if (!relative) return '未知'
  const pieces: string[] = []
  if (relative.extra_total_transit_seconds != null) {
    pieces.push(`总通勤 +${formatDuration(relative.extra_total_transit_seconds)}`)
  }
  if (relative.extra_city_core_transit_seconds != null) {
    pieces.push(`到核心 +${formatDuration(relative.extra_city_core_transit_seconds)}`)
  }
  if (relative.extra_distance_to_city_core_meters != null) {
    pieces.push(`空间距离 +${formatDistance(relative.extra_distance_to_city_core_meters)}`)
  }
  return pieces.length ? pieces.join('、') : '路线数值未知'
}

function formatMeters(meters: number | null | undefined) {
  return meters == null ? '待核实' : `${Math.round(meters)} 米`
}

function formatMoney(minor: number | null | undefined) {
  return minor == null ? '待核实' : `¥${(minor / 100).toFixed(0)}`
}

function userError(cause: unknown, fallback: string) {
  const message = cause instanceof Error ? cause.message : ''
  return message && !/^[A-Za-z0-9_.:-]+$/.test(message) ? message : fallback
}

function stopPolling() {
  if (pollTimer !== undefined) {
    window.clearTimeout(pollTimer)
    pollTimer = undefined
  }
}

function schedulePolling(next: HotelThinFlow) {
  stopPolling()
  const sessionActive = ['queued', 'discovering', 'running'].includes(next.status)
  const progressStatus = next.batch?.processing_progress?.status
  const ocrTerminal = ['completed', 'partial', 'incomplete', 'error', 'cancelled'].includes(progressStatus ?? '')
  const batchActive = next.batch !== null && ['received', 'processing'].includes(next.batch.status) && !ocrTerminal
  const nameOcrActive = ['pending', 'started'].includes(next.batch?.processing_progress?.status ?? '')
  const enrichmentActive = ['queued', 'leased', 'retry_wait'].includes(next.enrichment_job?.status ?? '')
  const finalizationActive = ['queued', 'leased', 'retry_wait'].includes(next.finalization_job?.status ?? '')
  const mealsActive = next.meal_completion?.status === 'pending'
  if (!sessionActive && !batchActive && !nameOcrActive && !enrichmentActive && !finalizationActive && !mealsActive) return
  pollTimer = window.setTimeout(() => { void load() }, 1500)
}

function syncLocalState(next: HotelThinFlow) {
  if (!namesDirty.value) draftNames.value = next.names.map(item => item.name)
  if (next.batch?.ranking_preference) rankingPreference.value = next.batch.ranking_preference
  const candidateTokens = next.shortlist?.candidates.map(candidate => candidate.selection_token) ?? []
  if (next.final_selection?.selection_token) {
    selectedToken.value = next.final_selection.selection_token
  } else if (!candidateTokens.includes(selectedToken.value)) {
    selectedToken.value = ''
  }
  if (next.meal_completion?.status === 'ready' && actionNotice.value) {
    actionNotice.value = '餐食候选已补齐，完整行程已更新。'
  }
}

async function load() {
  stopPolling()
  if (flow.value) refreshing.value = true
  else loading.value = true
  error.value = ''
  try {
    const next = await getHotelFlow(sessionId)
    flow.value = next
    syncLocalState(next)
    schedulePolling(next)
  } catch (cause) {
    error.value = userError(cause, '暂时无法读取酒店流程')
  } finally {
    loading.value = false
    refreshing.value = false
  }
}

async function selectArea(areaId: string) {
  if (!flow.value || flow.value.stale || flow.value.batch) return
  areaBusy.value = true
  actionError.value = ''
  try {
    await selectHotelArea(sessionId, {
      area_id: areaId,
      expected_area_id: flow.value.selected_area?.id ?? null,
    })
    await load()
  } catch (cause) {
    actionError.value = userError(cause, '选择住宿区域失败，请刷新后重试')
  } finally {
    areaBusy.value = false
  }
}

function chooseFiles(event: Event) {
  const input = event.target as HTMLInputElement
  selectedFiles.value = Array.from(input.files ?? []).slice(0, 3)
}

async function uploadImages() {
  if (!flow.value || flow.value.stale || flow.value.batch || !flow.value.selected_area || !selectedFiles.value.length) return
  uploadBusy.value = true
  actionError.value = ''
  try {
    await uploadHotelListImages(
      sessionId,
      selectedFiles.value,
      sourcePlatform.value,
      new Date().toISOString(),
      rankingPreference.value,
    )
    selectedFiles.value = []
    if (uploadInput.value) uploadInput.value.value = ''
    await load()
  } catch (cause) {
    actionError.value = userError(cause, '上传截图失败，请重试')
  } finally {
    uploadBusy.value = false
  }
}

async function retrySavedImages() {
  if (!flow.value?.batch || flow.value.stale || !canRetrySavedImages.value) return
  ocrRetryBusy.value = true
  actionError.value = ''
  try {
    await retryHotelListBatch(
      flow.value.batch.id,
      createIdempotencyKey('hotel-list-retry'),
    )
    await load()
  } catch (cause) {
    actionError.value = userError(cause, '重新识别失败，请稍后再试')
  } finally {
    ocrRetryBusy.value = false
  }
}

function addName() {
  if (draftNames.value.length >= 100) {
    actionError.value = '名称最多添加 100 项'
    return
  }
  draftNames.value.push('')
  namesDirty.value = true
  actionError.value = ''
}

function removeName(index: number) {
  if (draftNames.value.length <= 1) {
    actionError.value = '请至少保留一个酒店名称'
    return
  }
  draftNames.value.splice(index, 1)
  namesDirty.value = true
  actionError.value = ''
}

async function saveNames() {
  if (!flow.value || flow.value.stale || !namesDirty.value) return
  const names = draftNames.value.map(name => name.trim()).filter(Boolean)
  if (!names.length) {
    actionError.value = '请至少保留一个酒店名称'
    return
  }
  if (new Set(names).size !== names.length) {
    actionError.value = '酒店名称不能重复'
    return
  }
  namesBusy.value = true
  actionError.value = ''
  try {
    await editHotelNames(sessionId, {
      names,
      expected_digest: flow.value.current_names_digest,
    })
    namesDirty.value = false
    await load()
  } catch (cause) {
    actionError.value = userError(cause, '保存名称失败，请刷新后重试')
  } finally {
    namesBusy.value = false
  }
}

async function confirmNames() {
  if (!flow.value || flow.value.stale || flow.value.name_confirmation.confirmed || namesDirty.value || !flow.value.names.length) return
  namesBusy.value = true
  actionError.value = ''
  try {
    await confirmHotelNames(sessionId, { expected_digest: flow.value.current_names_digest })
    await load()
  } catch (cause) {
    actionError.value = userError(cause, '确认名称失败，请刷新后重试')
  } finally {
    namesBusy.value = false
  }
}

async function retryEnrichment() {
  if (!flow.value || flow.value.stale || !flow.value.name_confirmation.confirmed) return
  namesBusy.value = true
  actionError.value = ''
  try {
    await retryHotelEnrichment(sessionId, { expected_digest: flow.value.confirmed_digest ?? flow.value.current_names_digest })
    await load()
  } catch (cause) {
    actionError.value = userError(cause, '重新整理候选失败，请刷新后重试')
  } finally {
    namesBusy.value = false
  }
}

async function submitFinal() {
  if (!flow.value || flow.value.stale || !selectedToken.value || !flow.value.shortlist) return
  finalBusy.value = true
  actionError.value = ''
  try {
    await selectFinalHotel(sessionId, {
      selection_token: selectedToken.value,
      expected_shortlist_id: flow.value.shortlist.id,
      expected_digest: flow.value.shortlist.digest,
    })
    await load()
  } catch (cause) {
    actionError.value = userError(cause, '提交最终酒店失败，请刷新后重试')
  } finally {
    finalBusy.value = false
  }
}

async function retryFinal() {
  if (!flow.value?.final_selection?.selection_token || !flow.value.shortlist || flow.value.stale) return
  selectedToken.value = flow.value.final_selection.selection_token
  await submitFinal()
}

async function retryMeals() {
  if (!flow.value || mealBusy.value) return
  mealBusy.value = true
  actionError.value = ''
  actionNotice.value = ''
  try {
    await retryHotelMeals(sessionId)
    actionNotice.value = '餐食补齐任务已启动，页面会自动更新进度。'
    await load()
  } catch (cause) {
    actionError.value = userError(cause, '餐食候选恢复失败，请稍后再试')
  } finally {
    mealBusy.value = false
  }
}

onMounted(() => { void load() })
onBeforeUnmount(stopPolling)
</script>

<style scoped>
:global(*) {
  box-sizing: border-box;
}

.thin-flow-page {
  width: calc(100% - 8px);
  max-width: 920px;
  min-width: 0;
  margin: 0 auto;
  padding: 8px 0 48px;
  overflow-wrap: anywhere;
}

.flow-header,
.section-heading,
.card-title-row,
.button-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.flow-header {
  align-items: flex-start;
  margin-bottom: 20px;
}

.flow-header h1,
.section-heading h2,
.area-card h3,
.candidate-card h3 {
  margin: 0;
  overflow-wrap: anywhere;
}

.flow-header h1 {
  font-size: clamp(24px, 6vw, 36px);
  line-height: 1.2;
}

.section-heading h2 {
  font-size: 22px;
}

.area-card h3,
.candidate-card h3 {
  margin-top: 8px;
  font-size: 20px;
}

.eyebrow {
  margin: 0 0 5px;
  color: #1677ff;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.08em;
}

.subtle {
  color: #667085;
}

.flow-card {
  min-width: 0;
  margin-top: 16px;
  padding: clamp(16px, 4vw, 24px);
  border: 1px solid #e4e7ec;
  border-radius: 16px;
  background: #fff;
  box-shadow: 0 5px 18px rgba(16, 24, 40, 0.05);
}

.page-state {
  padding: 48px 16px;
  text-align: center;
}

.error-state,
.action-error {
  color: #b42318;
}

.action-error {
  margin: 12px 0;
  padding: 12px 14px;
  border: 1px solid #fecdca;
  border-radius: 10px;
  background: #fff6f5;
}

.notice {
  padding: 12px 14px;
  border-radius: 10px;
}

.notice.warning {
  color: #7a2e0b;
  background: #fff4e5;
}

.stage-list {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.stage-item {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 7px;
  color: #98a2b3;
  font-size: 12px;
  line-height: 1.35;
  text-align: center;
}

.stage-item.current {
  color: #1677ff;
  font-weight: 700;
}

.stage-item.complete {
  color: #039855;
}

.stage-number {
  display: grid;
  width: 30px;
  height: 30px;
  margin: 0 auto;
  place-items: center;
  border: 1px solid currentColor;
  border-radius: 50%;
}

.flow-card p {
  line-height: 1.6;
}

.count-badge,
.success-label,
.tag,
.candidate-position {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  white-space: nowrap;
}

.count-badge {
  padding: 5px 10px;
  color: #344054;
  background: #f2f4f7;
  font-size: 13px;
}

.success-label {
  padding: 4px 9px;
  color: #027a48;
  background: #ecfdf3;
  font-size: 12px;
}

.tag,
.candidate-position {
  padding: 4px 8px;
  color: #175cd3;
  background: #eff8ff;
  font-size: 12px;
}

.attraction-list,
.reason-list {
  margin: 16px 0 0;
  padding: 0;
  list-style: none;
}

.funnel-card {
  margin-top: 14px;
  padding: 12px;
  border: 1px solid #f0c36d;
  border-radius: 10px;
  background: #fffaf0;
}

.attraction-list li {
  display: grid;
  grid-template-columns: 72px minmax(0, 1fr);
  gap: 5px 12px;
  padding: 12px 0;
  border-top: 1px solid #f2f4f7;
}

.attraction-list span,
.attraction-list small {
  color: #667085;
  font-size: 12px;
}

.attraction-list small {
  grid-column: 2;
  overflow-wrap: anywhere;
}

.area-grid,
.candidate-list {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  margin-top: 18px;
}

.candidate-list {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.area-card,
.candidate-card {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 10px;
  padding: 16px;
  border: 1px solid #e4e7ec;
  border-radius: 12px;
}

.area-card.selected,
.candidate-card.selected {
  border-color: #1677ff;
  box-shadow: 0 0 0 2px rgba(22, 119, 255, 0.12);
}

.area-card p,
.candidate-card p {
  margin: 0;
}

.facts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin: 4px 0;
}

.facts div {
  min-width: 0;
  padding: 9px;
  border-radius: 9px;
  background: #f8f9fc;
}

.facts dt {
  color: #667085;
  font-size: 12px;
}

.facts dd {
  margin: 3px 0 0;
  color: #101828;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.candidate-facts {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

.reason-list {
  padding-left: 18px;
  list-style: disc;
  color: #475467;
  font-size: 13px;
}

.form-row {
  display: grid;
  grid-template-columns: 90px minmax(0, 1fr);
  align-items: center;
  gap: 12px;
  margin: 16px 0;
}

input,
select,
button {
  min-height: 44px;
  min-width: 0;
  max-width: 100%;
  font: inherit;
  overflow-wrap: anywhere;
}

input,
select {
  width: 100%;
  padding: 8px 10px;
  border: 1px solid #d0d5dd;
  border-radius: 8px;
  background: #fff;
}

button {
  padding: 8px 14px;
  border: 1px solid transparent;
  border-radius: 8px;
  cursor: pointer;
  font-weight: 600;
  transition: opacity 0.15s ease, background 0.15s ease;
}

button:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.primary-action {
  color: #fff;
  background: #1677ff;
}

.primary-action:hover:not(:disabled) {
  background: #0958d9;
}

.secondary-action,
.icon-action {
  color: #344054;
  border-color: #d0d5dd;
  background: #fff;
}

.secondary-action:hover:not(:disabled),
.icon-action:hover:not(:disabled) {
  background: #f9fafb;
}

.full-width {
  width: 100%;
}

.file-picker {
  display: flex;
  min-height: 44px;
  align-items: center;
  justify-content: center;
  padding: 8px 12px;
  border: 1px dashed #98a2b3;
  border-radius: 8px;
  cursor: pointer;
}

.file-picker input {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
}

.name-list {
  display: grid;
  gap: 8px;
  margin: 16px 0;
}

.name-row {
  display: grid;
  grid-template-columns: 28px minmax(0, 1fr) auto;
  align-items: center;
  gap: 8px;
}

.name-row label {
  color: #667085;
  text-align: center;
}

.empty-state {
  padding: 18px 0;
  color: #667085;
  text-align: center;
}

.area-discovery-pending {
  display: flex;
  min-height: 92px;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 18px;
  color: #475467;
  border: 1px dashed #b2ccff;
  border-radius: 10px;
  background: #f5f8ff;
}

.loading-spinner {
  width: 18px;
  height: 18px;
  flex: 0 0 auto;
  border: 2px solid #b2ccff;
  border-top-color: #1677ff;
  border-radius: 50%;
  animation: hotel-thin-spin 0.85s linear infinite;
}

@keyframes hotel-thin-spin {
  to { transform: rotate(360deg); }
}

.success-copy {
  color: #027a48;
}

@media (max-width: 900px) {
  .thin-flow-page {
    padding-inline: 4px;
  }

  .stage-list {
    grid-template-columns: repeat(3, minmax(0, 1fr));
    row-gap: 12px;
  }

  .area-grid,
  .candidate-list {
    grid-template-columns: minmax(0, 1fr);
  }

  .candidate-facts {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 420px) {
  .flow-header {
    align-items: stretch;
    flex-direction: column;
  }

  .flow-header .secondary-action {
    width: 100%;
  }

  .section-heading,
  .card-title-row,
  .button-row {
    align-items: flex-start;
    flex-direction: column;
  }

  .button-row > button,
  .area-card button,
  .candidate-card button {
    width: 100%;
  }

  .form-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 6px;
  }

  .name-row {
    grid-template-columns: 24px minmax(0, 1fr);
  }

  .name-row .icon-action {
    grid-column: 2;
    justify-self: start;
  }
}

/* 第二阶段：把紧凑手机流程与宽屏比较视图放进同一套品牌令牌。 */
.thin-flow-page {
  display: grid;
  width: min(100%, 1320px);
  max-width: 1320px;
  grid-template-columns: minmax(0, 1fr);
  align-content: start;
  gap: 16px;
  padding: 8px 0 48px;
  color: var(--journey-ink);
}

.flow-header {
  align-items: flex-end;
  gap: 16px;
  margin-bottom: 0;
  padding: 0 2px 2px;
}

.flow-header h1,
.section-heading h2 {
  color: var(--journey-ink);
  font-family: var(--journey-serif);
  letter-spacing: 0.015em;
}

.flow-header h1 {
  font-size: clamp(25px, 3vw, 36px);
  line-height: 1.22;
}

.flow-header .subtle {
  margin: 8px 0 0;
  color: var(--journey-muted);
  font-size: 14px;
}

.eyebrow {
  color: var(--journey-terracotta);
  font-size: 12px;
  letter-spacing: 0.12em;
}

.subtle {
  color: var(--journey-muted);
}

.flow-card {
  min-width: 0;
  grid-column: 1 / -1;
  margin: 0;
  padding: clamp(16px, 2.2vw, 26px);
  border: 1px solid rgba(128, 111, 89, 0.2);
  border-radius: var(--journey-radius);
  background: var(--journey-card);
  box-shadow: var(--journey-shadow);
}

.section-heading,
.card-title-row {
  align-items: flex-start;
}

.section-heading h2 {
  font-size: clamp(20px, 2vw, 24px);
  line-height: 1.3;
}

.area-card h3,
.candidate-card h3 {
  color: var(--journey-ink);
  font-size: clamp(18px, 1.65vw, 21px);
  line-height: 1.4;
}

.stage-list {
  position: sticky;
  z-index: 20;
  top: 76px;
  grid-column: 1 / -1;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid rgba(128, 111, 89, 0.18);
  border-radius: 16px;
  background: rgba(246, 241, 232, 0.96);
  box-shadow: 0 8px 22px rgba(49, 61, 54, 0.07);
  backdrop-filter: blur(12px);
}

.stage-item {
  gap: 6px;
  color: #85867d;
  font-size: 12px;
}

.stage-item.current {
  color: var(--journey-green-dark);
}

.stage-item.complete {
  color: var(--journey-green);
}

.stage-number {
  width: 30px;
  height: 30px;
  border-color: currentColor;
  background: rgba(255, 253, 248, 0.8);
  font-weight: 650;
}

.stage-item.current .stage-number {
  color: #fff;
  border-color: var(--journey-green);
  background: var(--journey-green);
}

.stage-item.complete .stage-number {
  background: rgba(63, 102, 90, 0.1);
}

.count-badge {
  padding: 6px 10px;
  color: var(--journey-green-dark);
  background: rgba(63, 102, 90, 0.1);
  font-weight: 650;
}

.success-label {
  padding: 5px 10px;
  color: var(--journey-green-dark);
  background: rgba(63, 102, 90, 0.12);
  font-weight: 650;
}

.tag,
.candidate-position {
  padding: 5px 9px;
  color: #875338;
  background: rgba(199, 119, 74, 0.12);
  font-weight: 650;
}

.area-grid,
.candidate-list {
  gap: 14px;
  margin-top: 18px;
}

.area-card,
.candidate-card {
  gap: 12px;
  padding: clamp(14px, 1.6vw, 20px);
  border: 1px solid rgba(128, 111, 89, 0.23);
  border-radius: 16px;
  background: rgba(255, 253, 248, 0.76);
  transition: border-color 0.18s ease, box-shadow 0.18s ease, background 0.18s ease;
}

.area-card.selected,
.candidate-card.selected {
  border-color: var(--journey-green);
  background: rgba(255, 253, 248, 0.98);
  box-shadow: 0 0 0 2px rgba(63, 102, 90, 0.13), 0 10px 24px rgba(49, 61, 54, 0.08);
}

.facts {
  gap: 8px;
}

.facts div {
  padding: 10px;
  border: 1px solid rgba(128, 111, 89, 0.12);
  border-radius: 11px;
  background: rgba(63, 102, 90, 0.045);
}

.facts dt {
  color: var(--journey-muted);
  line-height: 1.45;
}

.facts dd {
  color: var(--journey-ink);
  line-height: 1.45;
}

.reason-list {
  color: #59635e;
}

.attraction-list li {
  border-color: rgba(128, 111, 89, 0.18);
}

.attraction-list span,
.attraction-list small,
.name-row label {
  color: var(--journey-muted);
}

.funnel-card {
  border-color: rgba(199, 119, 74, 0.28);
  border-radius: 13px;
  background: rgba(199, 119, 74, 0.075);
}

.page-state {
  grid-column: 1 / -1;
  border: 1px solid rgba(128, 111, 89, 0.18);
  border-radius: var(--journey-radius);
  background: var(--journey-card);
}

.action-error {
  color: #914a35;
  border-color: rgba(199, 119, 74, 0.32);
  border-radius: 12px;
  background: rgba(199, 119, 74, 0.09);
}

.notice.warning {
  color: #805337;
  border: 1px solid rgba(199, 119, 74, 0.26);
  background: rgba(199, 119, 74, 0.09);
}

.warning-text {
  color: #875338;
}

.area-discovery-pending {
  min-height: 104px;
  border-color: rgba(63, 102, 90, 0.38);
  border-radius: 14px;
  color: var(--journey-green-dark);
  background: rgba(63, 102, 90, 0.06);
}

.loading-spinner {
  border-color: rgba(63, 102, 90, 0.24);
  border-top-color: var(--journey-green);
}

.empty-state {
  padding: 22px 16px;
  border: 1px dashed rgba(128, 111, 89, 0.3);
  border-radius: 14px;
  color: var(--journey-muted);
  background: rgba(255, 253, 248, 0.62);
}

.area-empty-state {
  margin-top: 14px;
}

.success-copy {
  color: var(--journey-green-dark);
}

input,
select {
  border-color: rgba(128, 111, 89, 0.36);
  border-radius: 11px;
  color: var(--journey-ink);
  background: rgba(255, 253, 248, 0.92);
}

input:focus-visible,
select:focus-visible,
button:focus-visible,
a:focus-visible {
  outline: 3px solid rgba(63, 102, 90, 0.24);
  outline-offset: 2px;
}

button,
.primary-action,
.secondary-action,
.icon-action {
  min-height: 44px;
  border-radius: 11px;
}

.primary-action {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 10px 16px;
  color: #fff;
  border-color: var(--journey-green);
  background: var(--journey-green);
  text-align: center;
  text-decoration: none;
}

.primary-action:hover:not(:disabled) {
  color: #fff;
  border-color: var(--journey-green-dark);
  background: var(--journey-green-dark);
}

.secondary-action,
.icon-action {
  padding: 9px 14px;
  color: var(--journey-green-dark);
  border-color: rgba(63, 102, 90, 0.28);
  background: rgba(255, 253, 248, 0.84);
}

.secondary-action:hover:not(:disabled),
.icon-action:hover:not(:disabled) {
  color: var(--journey-green-dark);
  border-color: rgba(63, 102, 90, 0.48);
  background: rgba(63, 102, 90, 0.07);
}

.candidate-card.selected .secondary-action {
  color: #fff;
  border-color: var(--journey-green);
  background: var(--journey-green);
}

.file-picker {
  min-height: 48px;
  border-color: rgba(63, 102, 90, 0.42);
  border-radius: 12px;
  color: var(--journey-green-dark);
  background: rgba(63, 102, 90, 0.04);
}

.name-row input {
  min-height: 46px;
}

.thin-flow-page > .action-error,
.thin-flow-page > .success-copy,
.thin-flow-page > .notice.warning {
  grid-column: 1 / -1;
  margin: 0;
}

@media (min-width: 680px) {
  .area-grid,
  .candidate-list {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (min-width: 901px) {
  .thin-flow-page {
    grid-template-columns: repeat(12, minmax(0, 1fr));
    gap: 18px;
  }

  .thin-flow-page > .flow-header,
  .thin-flow-page > .stage-list,
  .thin-flow-page > .page-state {
    grid-column: 1 / -1;
  }

  .thin-flow-page > [data-testid="hotel-thin-upload-step"] {
    grid-column: span 5;
    align-self: start;
  }

  .thin-flow-page > [data-testid="hotel-thin-names-step"] {
    grid-column: span 7;
    align-self: start;
  }
}

@media (min-width: 1200px) {
  .area-grid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  .candidate-list {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 900px) {
  .thin-flow-page {
    gap: 14px;
    padding-inline: 0;
  }

  .stage-list {
    top: 112px;
    row-gap: 10px;
  }
}

@media (max-width: 679px) {
  .area-grid,
  .candidate-list {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 420px) {
  .flow-header {
    align-items: flex-end;
    flex-direction: row;
    gap: 10px;
  }

  .flow-header .secondary-action {
    width: auto;
    flex: 0 0 auto;
    padding-inline: 12px;
  }

  .section-heading,
  .card-title-row {
    align-items: flex-start;
    flex-direction: row;
  }

  .section-heading {
    gap: 8px;
  }

  .section-heading h2 {
    font-size: 20px;
  }

  .card-title-row {
    gap: 8px;
  }

  .button-row {
    align-items: stretch;
    flex-direction: column;
  }

  .button-row > button,
  .area-card button,
  .candidate-card button {
    width: 100%;
  }

  .form-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 6px;
  }

  .name-row {
    grid-template-columns: 24px minmax(0, 1fr);
  }

  .name-row .icon-action {
    grid-column: 2;
    justify-self: start;
  }
}
</style>
