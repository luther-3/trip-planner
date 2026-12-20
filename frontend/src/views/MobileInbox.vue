<template>
  <main class="mobile-inbox" data-testid="mobile-inbox">
    <header class="inbox-header">
      <router-link class="back-link" to="/mobile">‹ 返回行旅计划</router-link>
      <p class="eyebrow">先保存到本机，再决定是否交给电脑</p>
      <h1>资料收件箱</h1>
      <p class="inbox-intro">文字和截图会先写入这台设备的私有存储。不会自动上传，也不会在手机上运行识别或规划。</p>
      <div class="connection-note" :class="{ connected: connectionActive }" data-testid="inbox-connection-state" role="status">
        <span class="connection-dot" aria-hidden="true"></span>
        <div>
          <strong>{{ connectionActive ? '当前已连接电脑' : settings ? '已记住电脑，不等于已连接' : '当前未连接电脑' }}</strong>
          <p v-if="connectionActive">只有你明确提交时才会发送所选资料。</p>
          <p v-else>可以继续离线暂存；提交前请回首页连接电脑。</p>
        </div>
        <router-link v-if="!connectionActive" class="connection-home-link" to="/mobile">回首页连接</router-link>
      </div>
    </header>

    <p v-if="pageMessage" class="page-message" :class="messageKind" role="status" aria-live="polite" data-testid="inbox-page-message">
      {{ pageMessage }}
      <button v-if="hasUnsavedInput" type="button" class="inline-action" @click="discardPendingInput">丢弃未保存输入</button>
    </p>

    <section class="inbox-card capture-card" aria-labelledby="capture-title" data-testid="inbox-capture">
      <div class="section-heading">
        <div>
          <p class="eyebrow">本机草稿</p>
          <h2 id="capture-title">保存新资料</h2>
        </div>
        <span class="local-only-pill">不会自动上传</span>
      </div>
      <p class="section-copy">保存成功后会从本机存储读回校验；原图保留原始字节，不做压缩或改写。</p>

      <div class="capture-mode" role="group" aria-label="资料类型">
        <button type="button" :class="{ selected: captureMode === 'text' }" :aria-pressed="captureMode === 'text'" :disabled="busy" data-testid="capture-text-mode" @click="captureMode = 'text'">粘贴或输入文字</button>
        <button type="button" :class="{ selected: captureMode === 'images' }" :aria-pressed="captureMode === 'images'" :disabled="busy" data-testid="capture-image-mode" @click="captureMode = 'images'">选择或粘贴截图</button>
      </div>

      <form class="capture-form" @submit.prevent="saveLocalDraft">
        <template v-if="captureMode === 'text'">
          <label class="field-label" for="inbox-capture-text">文字内容</label>
          <textarea
            id="inbox-capture-text"
            v-model="newText"
            data-testid="inbox-capture-text"
            maxlength="200000"
            rows="7"
            :disabled="busy"
            placeholder="粘贴旅行笔记、餐饮信息或给自己的资料"
            @input="markCaptureDirty"
          ></textarea>
          <small class="field-hint">最多 200,000 个字符；文字暂存只会创建本机草稿。</small>
        </template>

        <template v-else>
          <label class="field-label" for="inbox-image-files">图片资料</label>
          <input
            id="inbox-image-files"
            ref="imageInput"
            class="file-input"
            data-testid="inbox-image-input"
            type="file"
            accept="image/jpeg,image/png,image/webp"
            multiple
            :disabled="busy"
            @change="handleFileSelection"
          />
          <div class="image-picker" tabindex="0" role="group" aria-label="图片选择和粘贴区" data-testid="inbox-image-paste-zone" @paste="handleImagePaste">
            <span class="picker-mark" aria-hidden="true">图</span>
            <div class="picker-copy">
              <strong>从设备选择图片</strong>
              <p>也可先点这里，再粘贴剪贴板中的图片。</p>
            </div>
            <label class="picker-button" for="inbox-image-files">选择文件</label>
          </div>
          <div v-if="selectedFiles.length" class="selected-files" data-testid="selected-inbox-files">
            <div v-for="(file, index) in selectedFiles" :key="`${file.name}-${file.size}-${index}`" class="selected-file">
              <span class="file-mark" aria-hidden="true">图</span>
              <span class="file-copy"><strong>{{ file.name || `图片 ${index + 1}` }}</strong><small>{{ formatBytes(file.size) }}</small></span>
              <button type="button" class="remove-file" :disabled="busy" :aria-label="`移除图片 ${file.name || index + 1}`" @click="removeSelectedFile(index)">移除</button>
            </div>
          </div>
          <p class="field-hint">本机草稿最多 4 张、单张 10 MiB、合计 16 MiB；仅接受 JPEG、PNG 或 WebP，最多 25,000,000 像素/张。</p>
        </template>

        <p v-if="captureMode === 'text' && selectedFiles.length" class="inline-warning" data-testid="hidden-image-input-warning">还有未保存的图片选择；请切换到图片模式保存，或明确清除后再保存文字。</p>
        <p v-if="captureMode === 'images' && newText.trim()" class="inline-warning" data-testid="hidden-text-input-warning">还有未保存的文字输入；请切回文字模式保存，或明确清除后再保存图片。</p>

        <label class="field-label" for="inbox-purpose-hint">用途提示（可暂不选择）</label>
        <select id="inbox-purpose-hint" v-model="purposeHint" data-testid="inbox-purpose-hint" :disabled="busy" @change="markCaptureDirty">
          <option value="undecided">暂不选择</option>
          <option value="knowledge">知识资料</option>
          <option value="hotel" :disabled="captureMode === 'text'">酒店列表截图（仅图片）</option>
        </select>
        <p v-if="captureMode === 'text' && purposeHint === 'hotel'" class="inline-warning">文字草稿不能作为酒店截图；请把用途改为知识资料或暂不选择。</p>

        <label class="field-label" for="inbox-city-hint">城市（可留空）</label>
        <input id="inbox-city-hint" v-model="cityHint" data-testid="inbox-city-hint" maxlength="100" placeholder="例如：重庆" :disabled="busy" @input="markCaptureDirty" />

        <p v-if="captureError" class="inline-error" role="alert" data-testid="capture-error">{{ captureError }}</p>
        <div class="form-actions">
          <button class="primary-action" type="submit" :disabled="busy || !canSaveLocal" data-testid="save-inbox-local">
            {{ operation === 'save' ? '正在校验并保存…' : '保存到本机' }}
          </button>
          <button v-if="captureTouched" class="secondary-action" type="button" :disabled="busy" @click="clearCapture">清除未保存输入</button>
        </div>
      </form>
    </section>

    <section class="inbox-card draft-list-card" aria-labelledby="draft-list-title">
      <div class="section-heading">
        <div>
          <p class="eyebrow">仅本机可见</p>
          <h2 id="draft-list-title">已保存的草稿</h2>
        </div>
        <span class="draft-count" data-testid="inbox-draft-count">{{ loadingDrafts ? '…' : drafts.length }}</span>
      </div>
      <p v-if="draftReadError" class="inline-error" role="alert" data-testid="draft-read-error">本机草稿存储暂时无法读取；没有把有效资料当作空列表，也没有覆盖任何内容。</p>
      <p v-else-if="invalidDraftCount > 0" class="inline-warning" data-testid="invalid-draft-warning">有 {{ invalidDraftCount }} 份损坏或不支持的草稿已隔离；其他有效草稿仍可读取。</p>
      <p v-if="loadingDrafts && !draftReadError" class="loading-copy" aria-live="polite">正在读取本机草稿…</p>
      <div v-else-if="drafts.length" class="draft-list" data-testid="inbox-draft-list">
        <button
          v-for="view in drafts"
          :key="view.draft.draft_id"
          type="button"
          class="draft-row"
          :class="{ active: activeDraftId === view.draft.draft_id }"
          :aria-pressed="activeDraftId === view.draft.draft_id"
          :disabled="busy"
          :data-testid="`inbox-draft-${view.draft.input_type}`"
          @click="openDraft(view.draft.draft_id)"
        >
          <span class="draft-mark" aria-hidden="true">{{ view.draft.input_type === 'text' ? '文' : '图' }}</span>
          <span class="draft-copy">
            <strong>{{ draftTitle(view) }}</strong>
            <small>{{ purposeHintLabel(view.draft.purpose_hint) }} · 暂存于 {{ formatDateTime(view.draft.created_at) }}</small>
          </span>
          <span class="delivery-pill" :class="`delivery-${view.delivery}`">{{ deliveryLabel(view) }}</span>
        </button>
      </div>
      <div v-else-if="!draftReadError && !loadingDrafts" class="empty-drafts" data-testid="empty-inbox-drafts">
        <span class="empty-mark" aria-hidden="true">收</span>
        <strong>还没有本机草稿</strong>
        <p>先输入文字或选择图片，再点“保存到本机”。连接电脑不是暂存的前提。</p>
      </div>
    </section>

    <section v-if="activeDraft" class="inbox-card selected-draft-card" aria-labelledby="selected-draft-title" data-testid="selected-inbox-draft">
      <div class="section-heading draft-detail-heading">
        <div>
          <p class="eyebrow">本机原始资料</p>
          <h2 id="selected-draft-title">{{ activeDraft.draft.input_type === 'text' ? '文字草稿' : '图片草稿' }}</h2>
          <small>暂存于 {{ formatDateTime(activeDraft.draft.created_at) }} · {{ purposeHintLabel(activeDraft.draft.purpose_hint) }}</small>
        </div>
        <span class="delivery-pill" :class="`delivery-${activeDraft.delivery}`" data-testid="inbox-delivery-state">{{ deliveryLabel(activeDraft) }}</span>
      </div>
      <p v-if="activeDraft.warning" class="inline-warning" role="status">这份草稿有需要注意的存储状态；原资料仍保留，请先核对后再操作。</p>
      <p v-if="submitError" class="inline-error" role="alert" data-testid="inbox-submit-error">{{ submitError }}</p>
      <p v-if="previewError" class="inline-error" role="alert" data-testid="draft-image-read-error">图片字节暂时无法校验读回；没有将这份草稿标为可完整读取。</p>
      <div v-if="activeDraft.draft.input_type === 'text'" class="saved-text" data-testid="saved-draft-text">{{ activeDraft.draft.text }}</div>
      <div v-else class="saved-images" data-testid="saved-draft-images">
        <figure v-for="image in activeDraft.draft.images" :key="image.asset_id" class="saved-image">
          <img v-if="imageUrl(image.asset_id)" :src="imageUrl(image.asset_id)" alt="从本机私有存储读回的原始图片" />
          <div v-else class="image-unavailable">{{ previewLoading ? '正在从本机读回图片…' : '图片预览暂不可用' }}</div>
          <figcaption>{{ image.mime_type }} · {{ formatBytes(image.byte_size) }} · {{ image.pixel_width }} × {{ image.pixel_height }}</figcaption>
        </figure>
      </div>

      <div v-if="activeDraft.receipt" class="receipt-panel" data-testid="inbox-receipt">
        <div class="receipt-symbol" aria-hidden="true">✓</div>
        <div>
          <strong>电脑已持久接收</strong>
          <p>{{ targetKindLabel(activeDraft.receipt.target_kind) }}已保存，接收于 {{ formatDateTime(activeDraft.receipt.received_at) }}。这只代表资料与初始任务已持久提交，不代表识别或发布已完成。</p>
        </div>
      </div>
      <p v-else-if="activeDraft.delivery === 'unconfirmed' && activeDraft.submission_outcome === 'rejected'" class="rejected-panel" role="status" data-testid="inbox-rejected">
        电脑明确确认没有接收这份资料。原图和固定提交意图仍在本机；你可以重试同一份提交，或只删除本机副本，不能改目标或换 ID 重投。
      </p>
      <p v-else-if="activeDraft.delivery === 'unconfirmed' && activeDraft.submission_outcome !== 'context_stale'" class="uncertain-panel" role="status" data-testid="inbox-unconfirmed">
        电脑是否收到尚未确认。原图和固定提交意图仍保留；请先确认同一份提交，不能改目标、删除或换 ID 重投。
      </p>
      <p v-else-if="activeDraft.submission_outcome === 'context_stale'" class="stale-panel" role="status" data-testid="inbox-context-stale">
        电脑已确认这份酒店目标过期且没有接收资料。原图仍在本机；只有显式开始重新选择后，才可读取当前目标并提交新的固定意图。
      </p>

      <section v-if="activeDraft.receipt" class="processing-panel" aria-labelledby="processing-title">
        <div>
          <p class="eyebrow">独立于接收回执</p>
          <h3 id="processing-title">电脑处理状态</h3>
          <p v-if="activeDraft.status" class="processing-state" data-testid="inbox-processing-state">
            {{ processingStateLabel(activeDraft.status.processing_state) }} · {{ activeDraft.status.message }}
          </p>
          <p v-else class="processing-state" data-testid="inbox-processing-state">尚未手动读取最新处理状态。</p>
          <small v-if="activeDraft.status">上次查看于 {{ formatDateTime(activeDraft.status.checked_at) }}；离线时这是缓存状态。</small>
        </div>
        <button class="secondary-action" type="button" :disabled="busy || !connectionActive" data-testid="refresh-inbox-status" @click="refreshStatus">
          {{ operation === 'status' ? '正在读取…' : '手动刷新状态' }}
        </button>
      </section>

      <section v-if="!activeDraft.receipt" class="submit-panel" aria-labelledby="submit-title" data-testid="inbox-submit-panel">
        <div class="section-heading">
          <div>
            <p class="eyebrow">仅在你确认后发送</p>
            <h3 id="submit-title">提交到电脑</h3>
          </div>
        </div>
        <p class="section-copy">先读取当前电脑可接收的选项，再选择用途与现有目标。这里不会新建酒店区域或启动其他流程。</p>

        <button
          v-if="activeDraft.delivery !== 'unconfirmed' || (activeDraft.submission_outcome === 'context_stale' && staleReplacementStarted)"
          class="secondary-action options-action"
          type="button"
          :disabled="busy || !connectionActive || submissionTouched"
          data-testid="load-inbox-options"
          @click="loadOptions"
        >
          {{ operation === 'options' ? '正在读取…' : options ? '重新读取电脑选项' : '读取电脑收件选项' }}
        </button>
        <p v-if="!connectionActive" class="connection-required">已记住电脑不等于已连接。请回首页显式连接后再读取选项或提交；本机草稿可继续离线使用。</p>
        <p v-if="optionsError" class="inline-error" role="alert" data-testid="inbox-options-error">{{ optionsError }}</p>
        <p v-if="options && !options.hotel_targets.length" class="inline-warning" data-testid="no-hotel-targets">电脑当前没有可接收的酒店目标；请先在电脑现有酒店流程中选好区域。仍可继续本机暂存。</p>

        <p v-if="activeDraft.read_only" class="inline-warning" role="status" data-testid="draft-read-only-warning">这份草稿有无法确认的本机状态；为保护原资料，当前只读，不能改目标或删除。</p>

        <template v-else-if="activeDraft.submission_outcome === 'context_stale' && !staleReplacementStarted">
          <div class="fixed-submission stale-submission" data-testid="fixed-inbox-submission">
            <strong>电脑确认未接收：原酒店目标已过期</strong>
            <p>原图仍保存在本机。原提交不会改写或重发到其他目标。</p>
            <small>如果要继续，请明确清除旧的未发送选择，再读取电脑当前已有的酒店目标。</small>
          </div>
          <button class="primary-action retry-action" type="button" :disabled="busy" data-testid="replace-stale-inbox-target" @click="beginStaleReplacement">
            重新选择酒店目标
          </button>
        </template>

        <template v-else-if="activeDraft.delivery === 'unconfirmed' && activeDraft.submission && activeDraft.submission_outcome !== 'context_stale'">
          <div class="fixed-submission" data-testid="fixed-inbox-submission">
            <strong>{{ activeDraft.submission_outcome === 'rejected' ? '电脑明确未接收：原意图仍保留' : '固定提交意图已保存' }}</strong>
            <p>{{ submissionPurposeLabel(activeDraft.submission.purpose) }} · {{ manifestTargetLabel(activeDraft.submission) }}</p>
            <small>本机不会允许更换用途或目标。重新尝试会先查回执，并只重发同一份原资料。</small>
          </div>
          <button class="primary-action retry-action" type="button" :disabled="busy || !connectionActive" data-testid="confirm-inbox-receipt" @click="retryOriginalSubmission">
            {{ operation === 'submit' ? '正在核对原提交…' : activeDraft.submission_outcome === 'rejected' ? '重试同一份提交' : '确认接收状态 / 重试原提交' }}
          </button>
        </template>

        <template v-else-if="options && (activeDraft.delivery === 'local' || (activeDraft.submission_outcome === 'context_stale' && staleReplacementStarted))">
          <div class="submission-form">
            <label class="field-label" for="inbox-submit-purpose">本次提交用途</label>
            <select id="inbox-submit-purpose" v-model="submitPurpose" data-testid="inbox-submit-purpose" :disabled="busy" @change="markSubmissionDirty">
              <option value="">请选择用途</option>
              <option v-if="activeDraft.draft.input_type === 'text' && activeDraft.submission_outcome !== 'context_stale'" value="knowledge_text">作为文字知识资料</option>
              <option v-if="activeDraft.draft.input_type === 'images' && activeDraft.submission_outcome !== 'context_stale' && options.knowledge_images_enabled" value="knowledge_images">作为知识截图</option>
              <option v-if="activeDraft.draft.input_type === 'images' && options.hotel_images_enabled" value="hotel_list">作为酒店列表截图</option>
            </select>
            <p v-if="activeDraft.draft.input_type === 'images' && !options.knowledge_images_enabled && !options.hotel_images_enabled" class="field-hint">电脑当前未开放图片接收；这不影响已保存的本机草稿。</p>

            <template v-if="submitPurpose === 'knowledge_text' || submitPurpose === 'knowledge_images'">
              <label class="field-label" for="inbox-submit-city">城市（可留空）</label>
              <input id="inbox-submit-city" v-model="knowledgeCity" data-testid="inbox-submit-city" maxlength="100" placeholder="可沿用本机草稿的城市提示" :disabled="busy" @input="markSubmissionDirty" />
              <label class="field-label" for="inbox-source-url">来源链接（可留空）</label>
              <input id="inbox-source-url" v-model="sourceUrl" data-testid="inbox-source-url" type="url" maxlength="2048" placeholder="https://…" :disabled="busy" @input="markSubmissionDirty" />
              <label class="field-label" for="inbox-user-note">给电脑的备注（可留空）</label>
              <textarea id="inbox-user-note" v-model="userNote" data-testid="inbox-user-note" maxlength="2000" rows="3" :disabled="busy" placeholder="只作资料备注，不会当作系统指令" @input="markSubmissionDirty"></textarea>
            </template>

            <template v-if="submitPurpose === 'hotel_list'">
              <label class="field-label" for="inbox-hotel-target">现有酒店目标</label>
              <select id="inbox-hotel-target" v-model="hotelTargetIndex" data-testid="inbox-hotel-target" :disabled="busy" @change="markSubmissionDirty">
                <option value="">请选择电脑上已有的酒店流程</option>
                <option v-for="(target, index) in options.hotel_targets" :key="`${target.session_id}-${target.area_id}`" :value="String(index)">
                  {{ hotelTargetLabel(target) }}
                </option>
              </select>
              <label class="field-label" for="inbox-hotel-platform">截图平台</label>
              <select id="inbox-hotel-platform" v-model="hotelPlatform" data-testid="inbox-hotel-platform" :disabled="busy" @change="markSubmissionDirty">
                <option value="">请选择来源平台</option>
                <option value="ctrip">携程</option>
                <option value="meituan">美团</option>
                <option value="fliggy">飞猪</option>
              </select>
              <label class="field-label" for="inbox-captured-at">截图时间</label>
              <input id="inbox-captured-at" v-model="hotelCapturedAt" data-testid="inbox-captured-at" type="datetime-local" :disabled="busy" @input="markSubmissionDirty" />
              <p v-if="isDefaultCaptureTime" class="field-hint default-captured-note" data-testid="default-captured-note">默认暂存时间，请按实际截图时间修改；此时间不会被描述为已验证的拍摄时间。</p>
              <p v-else class="field-hint">按此设备本地时区提交截图时间。</p>
              <p v-if="activeDraft.draft.images.length > hotelImageLimit" class="inline-error">当前草稿有 {{ activeDraft.draft.images.length }} 张图片；酒店提交最多 {{ hotelImageLimit }} 张。原草稿不变，可另存合适数量的新稿。</p>
            </template>

            <p class="submission-caution">提交后只能以电脑持久回执确认已接收。接收和识别/审核/发布是不同状态；失败时原稿仍留在本机。</p>
            <button class="primary-action submit-action" type="button" :disabled="busy || !canSubmit" data-testid="submit-inbox-draft" @click="submitCurrentDraft">
              {{ operation === 'submit' ? '正在提交固定资料…' : '明确提交到这台电脑' }}
            </button>
          </div>
        </template>
      </section>

      <div class="draft-actions">
        <button class="danger-action" type="button" :disabled="busy || activeDraft.read_only || (activeDraft.delivery === 'unconfirmed' && !['context_stale', 'rejected'].includes(activeDraft.submission_outcome ?? ''))" data-testid="delete-local-draft" @click="deleteLocalDraft">
          只删除本机副本
        </button>
        <small v-if="activeDraft.read_only">只读状态下保留原资料，不提供删除操作。</small>
        <small v-else-if="activeDraft.delivery === 'unconfirmed' && !['context_stale', 'rejected'].includes(activeDraft.submission_outcome ?? '')">接收状态未知时，先确认回执后才能删除本机副本。</small>
        <small v-else-if="activeDraft.submission_outcome === 'rejected'">电脑已明确确认未接收；删除仅移除本机资料。</small>
        <small v-else-if="activeDraft.submission_outcome === 'context_stale'">电脑已明确确认未接收；删除仅移除本机资料和固定目标历史。</small>
        <small v-else>删除只影响此设备；电脑上已接收的资料与处理任务不会被删除。</small>
      </div>
    </section>
  </main>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate } from 'vue-router'
import { hasActiveMobileSession, readStoredComputer } from '@/mobile/connection'
import { InboxServiceError, inboxService } from '@/mobile/inbox-service'
import type {
  DraftView,
  InboxHotelTarget,
  InboxOptions,
  InboxSubmissionPurpose,
  InboxTargetKind,
  SubmissionManifest,
  SubmissionSelection
} from '@/mobile/inbox-types'

type CaptureMode = 'text' | 'images'
type PageMessageKind = 'success' | 'warning' | 'error' | 'info'
type Operation = 'list' | 'read' | 'save' | 'options' | 'submit' | 'status' | 'delete' | null

const captureMode = ref<CaptureMode>('text')
const newText = ref('')
const selectedFiles = ref<File[]>([])
const purposeHint = ref<'knowledge' | 'hotel' | 'undecided'>('undecided')
const cityHint = ref('')
const captureDirtyFlag = ref(false)
const captureError = ref('')
const imageInput = ref<HTMLInputElement | null>(null)

const drafts = ref<DraftView[]>([])
const activeDraftId = ref('')
const invalidDraftCount = ref(0)
const loadingDrafts = ref(true)
const draftReadError = ref(false)
const previewLoading = ref(false)
const previewError = ref(false)
const previewUrls = ref<Array<{ assetId: string; url: string }>>([])

const settings = ref<{ server_origin: string } | null>(null)
const connectionActive = ref(false)
const options = ref<InboxOptions | null>(null)
const optionsError = ref('')
const submitError = ref('')
const operation = ref<Operation>(null)
const staleReplacementStarted = ref(false)
const submitPurpose = ref<InboxSubmissionPurpose | ''>('')
const knowledgeCity = ref('')
const sourceUrl = ref('')
const userNote = ref('')
const hotelTargetIndex = ref('')
const hotelPlatform = ref<'ctrip' | 'meituan' | 'fliggy' | ''>('')
const hotelCapturedAt = ref('')
const defaultCapturedAt = ref('')
const submissionTouched = ref(false)
const pageMessage = ref('')
const messageKind = ref<PageMessageKind>('info')

const activeDraft = computed(() => drafts.value.find(view => view.draft.draft_id === activeDraftId.value) ?? null)
const busy = computed(() => operation.value !== null)
const captureTouched = computed(() => captureDirtyFlag.value || selectedFiles.value.length > 0)
const hasUnsavedInput = computed(() => captureTouched.value || submissionTouched.value)
const canSaveLocal = computed(() => captureMode.value === 'text'
  ? Boolean(newText.value.trim()) && purposeHint.value !== 'hotel' && selectedFiles.value.length === 0
  : selectedFiles.value.length > 0 && !newText.value.trim())
const hotelImageLimit = computed(() => Math.min(3, options.value?.hotel_limits.max_count ?? 3))
const selectedHotelTarget = computed<InboxHotelTarget | null>(() => {
  if (!options.value || hotelTargetIndex.value === '') return null
  return options.value.hotel_targets[Number(hotelTargetIndex.value)] ?? null
})
const isDefaultCaptureTime = computed(() => Boolean(defaultCapturedAt.value && hotelCapturedAt.value === defaultCapturedAt.value))
const canSubmit = computed(() => {
  const view = activeDraft.value
  const canUseLocalDraft = view?.delivery === 'local'
  const canReplaceConfirmedStaleTarget = view?.delivery === 'unconfirmed' && view.submission_outcome === 'context_stale' && staleReplacementStarted.value
  if (!view || view.read_only || (!canUseLocalDraft && !canReplaceConfirmedStaleTarget) || !connectionActive.value || !options.value || !submitPurpose.value) return false
  if (submitPurpose.value === 'knowledge_text') return view.draft.input_type === 'text'
  if (submitPurpose.value === 'knowledge_images') return view.submission_outcome !== 'context_stale' && view.draft.input_type === 'images' && options.value.knowledge_images_enabled
  return view.draft.input_type === 'images' && options.value.hotel_images_enabled && Boolean(selectedHotelTarget.value) && Boolean(hotelPlatform.value) && Boolean(hotelCapturedAt.value) && view.draft.images.length <= hotelImageLimit.value
})

onMounted(async () => {
  connectionActive.value = hasActiveMobileSession()
  try {
    const stored = await readStoredComputer()
    if (stored) settings.value = { server_origin: stored.server_origin }
  } catch {
    // A connection settings read failure is separate from local inbox storage.
  }
  await reloadDrafts()
})

onBeforeRouteLeave(() => guardUnsavedNavigation())
onBeforeRouteUpdate(() => guardUnsavedNavigation())

function guardUnsavedNavigation(): boolean {
  if (!hasUnsavedInput.value) return true
  showMessage('有尚未保存的输入或提交选项；请先保存、完成提交或显式丢弃，再离开或切换草稿。', 'warning')
  void nextTick(() => document.querySelector<HTMLElement>('[data-testid="inbox-page-message"]')?.scrollIntoView({ behavior: 'smooth', block: 'center' }))
  return false
}

function markCaptureDirty(): void {
  if (busy.value) return
  captureDirtyFlag.value = true
  captureError.value = ''
  pageMessage.value = ''
}

function markSubmissionDirty(): void {
  submissionTouched.value = true
  submitError.value = ''
  pageMessage.value = ''
}

function showMessage(message: string, kind: PageMessageKind): void {
  pageMessage.value = message
  messageKind.value = kind
}

function errorCode(error: unknown): string {
  if (error && typeof error === 'object' && 'code' in error) {
    const code = (error as { code?: unknown }).code
    return typeof code === 'string' ? code : ''
  }
  return ''
}

function friendlyInboxError(error: unknown): string {
  const code = errorCode(error)
  if (error instanceof InboxServiceError) return error.message
  if (code === 'not_connected') return '当前没有有效连接；请回首页显式连接电脑。本机草稿仍保留。'
  if (code === 'draft_not_found') return '本机没有找到这份草稿；其他有效草稿未受影响。'
  if (code === 'draft_read_only') return '这份草稿当前为只读状态；原资料未更改。'
  if (code === 'invalid_selection') return '提交信息不完整或不适用于此稿；本机草稿未更改。'
  if (code === 'options_unavailable') return '电脑当前无法提供收件选项；本机草稿仍保留。'
  if (code === 'submission_unconfirmed') return '电脑是否收到尚未确认；固定提交意图与原资料仍保留。'
  if (code === 'context_stale') return '所选酒店流程已变化；原图仍留在本机，请在电脑重新加载现有流程后，再读取当前目标。'
  if (code === 'storage_failed') return '本机私有存储操作失败；没有确认保存成功，也没有清除已有草稿。'
  if (code === 'receipt_invalid') return '电脑回执未通过完整性校验；不能确认已接收，本机原资料仍保留。'
  if (code === 'limit_exceeded' || code === 'mobile_inbox_too_large' || code === 'too_large' || code === 'image_too_large') return '资料超出图片数量、单图、总量或像素上限；原有本机草稿仍保留。'
  if (code === 'invalid_asset') return '图片的实际格式或像素尺寸未通过校验；之前的本机草稿未更改。'
  if (code === 'invalid_draft' || code === 'invalid_submission' || code === 'invalid_selection') return '资料内容或提交信息不符合要求；本机原资料仍保留。'
  if (code === 'mobile_inbox_too_large' || code === 'too_large' || code === 'image_too_large') return '资料超出图片数量、单图、总量或像素上限；原有本机草稿仍保留。'
  if (code === 'mobile_inbox_context_stale') return '所选酒店流程已变化；电脑没有接收这份资料。原图仍留在本机，请先在电脑重新加载现有流程，再读取当前目标。'
  if (code === 'mobile_inbox_conflict') return '这份草稿已绑定另一份固定提交意图；不会改目标或创建重复任务。'
  if (code === 'mobile_server_mismatch') return '电脑身份与这份草稿的来源不一致；资料仍保留在本机，不能转投其他电脑。'
  if (code === 'mobile_inbox_disabled') return '电脑当前未开放收件箱；资料仍保存在本机。'
  if (code === 'mobile_inbox_not_found') return '电脑暂时没有找到接收回执；是否已接收仍未知，请确认原提交，不要更换目标重投。'
  if (code === 'mobile_inbox_invalid') return '资料或回执未通过完整性校验；未确认电脑已接收，本机原资料仍保留。'
  if (code === 'mobile_reauth_required' || code === 'mobile_session_invalid') return '电脑连接已失效；请回首页重新连接后再操作。本机草稿仍保留。'
  if (code === 'inbox_storage_error' || code === 'storage_unavailable') return '本机私有存储操作失败；没有确认保存成功，也没有清除已有草稿。'
  return '操作未完成；没有将资料标为已保存或已接收。本机原内容仍保留，请检查连接后重试。'
}

async function reloadDrafts(): Promise<void> {
  operation.value = 'list'
  try {
    const result = await inboxService.listDrafts()
    drafts.value = result.drafts
    invalidDraftCount.value = result.invalid_count
    draftReadError.value = false
    if (activeDraftId.value && !result.drafts.some(view => view.draft.draft_id === activeDraftId.value)) activeDraftId.value = ''
  } catch {
    // Do not replace a previously loaded list with an empty one on a read error.
    draftReadError.value = true
  } finally {
    loadingDrafts.value = false
    operation.value = null
  }
}

function replaceDraftView(view: DraftView): void {
  const index = drafts.value.findIndex(candidate => candidate.draft.draft_id === view.draft.draft_id)
  if (index >= 0) drafts.value.splice(index, 1, view)
  else drafts.value.unshift(view)
  drafts.value.sort((left, right) => right.draft.created_at.localeCompare(left.draft.created_at))
  activeDraftId.value = view.draft.draft_id
}

function clearCapture(): void {
  newText.value = ''
  selectedFiles.value = []
  purposeHint.value = 'undecided'
  cityHint.value = ''
  captureDirtyFlag.value = false
  captureError.value = ''
  if (imageInput.value) imageInput.value.value = ''
}

function discardPendingInput(): void {
  clearCapture()
  resetSubmissionFields()
  pageMessage.value = ''
  showMessage('已按你的选择丢弃尚未保存的输入；现有本机草稿未变。', 'info')
}

function handleFileSelection(event: Event): void {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  // A cancelled chooser deliberately leaves the current selection unchanged.
  input.value = ''
  if (files.length) addSelectedFiles(files)
}

function handleImagePaste(event: ClipboardEvent): void {
  if (busy.value) return
  const items = Array.from(event.clipboardData?.items ?? [])
  const pasted = items
    .filter(item => item.kind === 'file' && item.type.startsWith('image/'))
    .map(item => item.getAsFile())
    .filter((file): file is File => file !== null)
    .map((file, index) => file.name ? file : new File([file], `pasted-image-${Date.now()}-${index + 1}`, { type: file.type, lastModified: file.lastModified }))
  if (pasted.length) {
    event.preventDefault()
    addSelectedFiles(pasted)
  }
}

function addSelectedFiles(files: File[]): void {
  if (busy.value) return
  const combined = [...selectedFiles.value, ...files]
  if (combined.length > 4) {
    captureError.value = '本机草稿最多 4 张图片；已保留之前选择的文件。'
    return
  }
  if (files.some(file => file.size > 10 * 1024 * 1024)) {
    captureError.value = '单张图片超过 10 MiB；已保留之前选择的文件。'
    return
  }
  if (combined.reduce((total, file) => total + file.size, 0) > 16 * 1024 * 1024) {
    captureError.value = '图片原始字节合计超过 16 MiB；已保留之前选择的文件。'
    return
  }
  const allowed = new Set(['image/jpeg', 'image/png', 'image/webp'])
  if (files.some(file => file.type && !allowed.has(file.type.toLowerCase()))) {
    captureError.value = '仅支持 JPEG、PNG 或 WebP 图片；已保留之前选择的文件。'
    return
  }
  selectedFiles.value = combined
  captureDirtyFlag.value = true
  captureError.value = ''
  pageMessage.value = ''
}

function removeSelectedFile(index: number): void {
  selectedFiles.value = selectedFiles.value.filter((_file, current) => current !== index)
  captureDirtyFlag.value = true
}

async function saveLocalDraft(): Promise<void> {
  if (busy.value || !canSaveLocal.value) return
  operation.value = 'save'
  captureError.value = ''
  pageMessage.value = ''
  try {
    const city = cityHint.value.trim() || null
    const hint = purposeHint.value
    const view = captureMode.value === 'text'
      ? await inboxService.createTextDraft({ text: newText.value, purpose_hint: hint, city_hint: city })
      : await inboxService.createImageDraft({ files: selectedFiles.value, purpose_hint: hint, city_hint: city })
    replaceDraftView(view)
    clearCapture()
    resetSubmissionFields()
    await loadPreview(view)
    await reloadDrafts()
    activeDraftId.value = view.draft.draft_id
    showMessage('草稿已保存到本机，私有资料读回校验成功；尚未发送给电脑。', 'success')
  } catch (error) {
    captureError.value = friendlyInboxError(error)
  } finally {
    operation.value = null
  }
}

async function openDraft(draftId: string): Promise<void> {
  if (busy.value) return
  if (hasUnsavedInput.value) {
    showMessage('有未保存输入；请先保存或显式丢弃后再切换草稿。', 'warning')
    return
  }
  operation.value = 'read'
  pageMessage.value = ''
  staleReplacementStarted.value = false
  previewError.value = false
  clearPreviewUrls()
  try {
    const view = await inboxService.readDraft(draftId)
    replaceDraftView(view)
    resetSubmissionFields(view)
    await loadPreview(view)
  } catch (error) {
    showMessage(friendlyInboxError(error), 'error')
  } finally {
    operation.value = null
  }
}

async function loadPreview(view: DraftView): Promise<void> {
  clearPreviewUrls()
  previewError.value = false
  if (view.draft.input_type !== 'images') return
  previewLoading.value = true
  try {
    for (const image of view.draft.images) {
      const blob = await inboxService.readDraftImage(view.draft.draft_id, image.asset_id)
      previewUrls.value.push({ assetId: image.asset_id, url: URL.createObjectURL(blob) })
    }
  } catch {
    previewError.value = true
    clearPreviewUrls()
  } finally {
    previewLoading.value = false
  }
}

function clearPreviewUrls(): void {
  for (const preview of previewUrls.value) URL.revokeObjectURL(preview.url)
  previewUrls.value = []
}

function imageUrl(assetId: string): string {
  return previewUrls.value.find(preview => preview.assetId === assetId)?.url ?? ''
}

async function loadOptions(): Promise<void> {
  if (busy.value || !connectionActive.value || submissionTouched.value) return
  operation.value = 'options'
  optionsError.value = ''
  submitError.value = ''
  try {
    const previousServer = options.value?.server_id
    const loaded = await inboxService.loadInboxOptions()
    options.value = loaded
    if (previousServer && previousServer !== loaded.server_id) {
      resetSubmissionFields(activeDraft.value ?? undefined)
      showMessage('当前连接的电脑已变化；请重新选择用途和目标。原本机草稿未变。', 'warning')
    } else {
      showMessage('已按你的请求读取当前电脑收件选项；尚未上传资料。', 'success')
    }
  } catch (error) {
    connectionActive.value = hasActiveMobileSession()
    optionsError.value = friendlyInboxError(error)
  } finally {
    operation.value = null
  }
}

function resetSubmissionFields(view: DraftView | null | undefined = activeDraft.value): void {
  submitPurpose.value = ''
  knowledgeCity.value = view?.draft.city_hint ?? ''
  sourceUrl.value = ''
  userNote.value = ''
  hotelTargetIndex.value = ''
  hotelPlatform.value = ''
  hotelCapturedAt.value = view ? toLocalDateTimeInput(view.draft.created_at) : ''
  defaultCapturedAt.value = hotelCapturedAt.value
  submissionTouched.value = false
  submitError.value = ''
}

function beginStaleReplacement(): void {
  const view = activeDraft.value
  if (!view || view.read_only || view.submission_outcome !== 'context_stale') return
  // This is an explicit user action after the computer proved no receipt was
  // committed. Keep the original immutable submission history and local bytes.
  options.value = null
  optionsError.value = ''
  resetSubmissionFields(view)
  staleReplacementStarted.value = true
  showMessage('已清除未发送的表单选择；原图与旧提交历史仍保留。请读取当前电脑选项后再选新目标。', 'info')
}

async function submitCurrentDraft(): Promise<void> {
  const view = activeDraft.value
  if (!view || !canSubmit.value || busy.value) return
  const selection = currentSelection()
  if (!selection) {
    submitError.value = '请补齐本次提交用途、现有酒店目标、来源平台和截图时间。'
    return
  }
  await submitFixedSelection(view.draft.draft_id, selection)
}

function currentSelection(): SubmissionSelection | null {
  if (submitPurpose.value === 'knowledge_text' || submitPurpose.value === 'knowledge_images') {
    return {
      purpose: submitPurpose.value,
      knowledge: {
        city_hint: knowledgeCity.value.trim() || null,
        source_url: sourceUrl.value.trim() || null,
        user_note: userNote.value.trim() || null
      }
    }
  }
  const platform = hotelPlatform.value
  if (submitPurpose.value === 'hotel_list' && selectedHotelTarget.value && platform && hotelCapturedAt.value) {
    const captured = new Date(hotelCapturedAt.value)
    if (!Number.isFinite(captured.getTime())) return null
    const target = selectedHotelTarget.value
    return {
      purpose: 'hotel_list',
      hotel: {
        session_id: target.session_id,
        trip_id: target.trip_id,
        trip_version_id: target.trip_version_id,
        plan_hash: target.plan_hash,
        area_id: target.area_id,
        context_hash: target.context_hash,
        source_platform: platform,
        captured_at: captured.toISOString()
      }
    }
  }
  return null
}

async function submitFixedSelection(draftId: string, selection: SubmissionSelection): Promise<void> {
  operation.value = 'submit'
  submitError.value = ''
  pageMessage.value = ''
  try {
    const view = await inboxService.submitDraft(draftId, selection)
    replaceDraftView(view)
    submissionTouched.value = false
    staleReplacementStarted.value = false
    if (view.delivery === 'received' && view.receipt) {
      resetSubmissionFields(view)
      showMessage('电脑已用持久回执确认接收；处理状态仍需单独手动刷新。', 'success')
    } else if (view.delivery === 'unconfirmed') {
      showMessage('电脑是否收到尚未确认；原图与固定提交意图已保留。请先确认同一份提交。', 'warning')
    } else {
      showMessage('提交未取得持久回执，当前仍只确认本机有草稿。', 'warning')
    }
  } catch (error) {
    if (errorCode(error) === 'context_stale') {
      const persistedView = error && typeof error === 'object' && 'view' in error
        ? (error as { view?: unknown }).view
        : null
      if (persistedView && typeof persistedView === 'object' && 'draft' in persistedView) {
        replaceDraftView(persistedView as DraftView)
      }
      submissionTouched.value = false
      staleReplacementStarted.value = false
    }
    submitError.value = friendlyInboxError(error)
    if (errorCode(error) === 'mobile_reauth_required' || errorCode(error) === 'mobile_session_invalid') connectionActive.value = false
  } finally {
    operation.value = null
  }
}

async function retryOriginalSubmission(): Promise<void> {
  const view = activeDraft.value
  if (!view || view.delivery !== 'unconfirmed' || !view.submission || busy.value) return
  if (!connectionActive.value) {
    submitError.value = '当前没有有效连接；请回首页连接原来的电脑后再确认接收状态。'
    return
  }
  await submitFixedSelection(view.draft.draft_id, selectionFromManifest(view.submission))
}

function selectionFromManifest(manifest: SubmissionManifest): SubmissionSelection {
  if (manifest.purpose === 'hotel_list' && manifest.hotel) return { purpose: 'hotel_list', hotel: manifest.hotel }
  if ((manifest.purpose === 'knowledge_text' || manifest.purpose === 'knowledge_images') && manifest.knowledge) {
    return { purpose: manifest.purpose, knowledge: manifest.knowledge }
  }
  // A validated persisted manifest should make this unreachable, but never
  // fall back to the currently edited form or silently invent a new target.
  throw new Error('Invalid persisted submission')
}

async function refreshStatus(): Promise<void> {
  const view = activeDraft.value
  if (!view?.receipt || busy.value || !connectionActive.value) return
  operation.value = 'status'
  submitError.value = ''
  try {
    const updated = await inboxService.refreshDraftStatus(view.draft.draft_id)
    replaceDraftView(updated)
    showMessage('已手动读取电脑处理状态；这是本次检查结果，不会自动轮询。', 'success')
  } catch (error) {
    submitError.value = friendlyInboxError(error)
    if (errorCode(error) === 'mobile_reauth_required' || errorCode(error) === 'mobile_session_invalid') connectionActive.value = false
  } finally {
    operation.value = null
  }
}

async function deleteLocalDraft(): Promise<void> {
  const view = activeDraft.value
  const knownNoReceipt = view?.submission_outcome === 'context_stale' || view?.submission_outcome === 'rejected'
  if (!view || busy.value || view.read_only || (view.delivery === 'unconfirmed' && !knownNoReceipt)) return
  const message = view.delivery === 'received'
    ? '只删除这台设备上的草稿副本和图片。电脑已接收的资料、回执和处理任务不会删除。继续吗？'
    : view.submission_outcome === 'rejected'
      ? '电脑已明确确认未接收。只删除这台设备上的草稿和图片；电脑端没有对应资料。继续吗？'
    : '只删除这台设备上的未发送草稿，不会影响其他草稿。继续吗？'
  if (!window.confirm(message)) return
  operation.value = 'delete'
  pageMessage.value = ''
  try {
    await inboxService.deleteDraft(view.draft.draft_id)
    clearPreviewUrls()
    drafts.value = drafts.value.filter(candidate => candidate.draft.draft_id !== view.draft.draft_id)
    activeDraftId.value = ''
    resetSubmissionFields(undefined)
    showMessage('已删除本机副本；电脑端条目与处理状态未更改。', 'success')
  } catch (error) {
    showMessage(friendlyInboxError(error), 'error')
  } finally {
    operation.value = null
  }
}

function draftTitle(view: DraftView): string {
  if (view.draft.input_type === 'images') return `${view.draft.images.length} 张原图`
  const firstLine = (view.draft.text ?? '').split(/\r?\n/).map(line => line.trim()).find(Boolean)
  return firstLine ? (firstLine.length > 34 ? `${firstLine.slice(0, 34)}…` : firstLine) : '文字草稿'
}

function purposeHintLabel(value: DraftView['draft']['purpose_hint']): string {
  return ({ knowledge: '提示：知识资料', hotel: '提示：酒店截图', undecided: '用途待选' })[value]
}

function deliveryLabel(view: DraftView): string {
  if (view.submission_outcome === 'context_stale') return '目标过期·未接收'
  if (view.submission_outcome === 'rejected') return '电脑拒收·未接收'
  return ({ local: '仅在本机', unconfirmed: '接收待确认', received: '电脑已接收' })[view.delivery]
}

function submissionPurposeLabel(value: InboxSubmissionPurpose): string {
  return ({ knowledge_text: '文字知识资料', knowledge_images: '知识截图', hotel_list: '酒店列表截图' })[value]
}

function targetKindLabel(value: InboxTargetKind): string {
  return value === 'knowledge_item' ? '知识条目' : '酒店列表批次'
}

function processingStateLabel(value: NonNullable<DraftView['status']>['processing_state']): string {
  return ({
    queued: '已排队', processing: '电脑正在处理', needs_review: '需要在电脑端审核',
    succeeded: '电脑流程已完成', failed: '电脑流程失败', deleted: '目标资料已回收', unknown: '状态暂时无法确认'
  })[value]
}

function hotelTargetLabel(target: InboxHotelTarget): string {
  const parts = [target.city, target.area_name, target.strategy_label].filter(Boolean)
  return parts.join(' · ') || '现有酒店流程'
}

function manifestTargetLabel(manifest: SubmissionManifest): string {
  if (manifest.purpose === 'hotel_list' && manifest.hotel) return '酒店截图已绑定到固定流程'
  return manifest.knowledge?.city_hint ? `${manifest.knowledge.city_hint}知识资料` : '知识资料'
}

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`
  return `${(value / (1024 * 1024)).toFixed(2)} MiB`
}

function formatDateTime(value: string): string {
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? date.toLocaleString() : '未知时间'
}

function toLocalDateTimeInput(value: string): string {
  const date = new Date(value)
  if (!Number.isFinite(date.getTime())) return ''
  const local = new Date(date.getTime() - date.getTimezoneOffset() * 60_000)
  return local.toISOString().slice(0, 16)
}

function discardBeforeUnload(event: BeforeUnloadEvent): void {
  if (!hasUnsavedInput.value) return
  event.preventDefault()
  event.returnValue = ''
}

window.addEventListener('beforeunload', discardBeforeUnload)

onBeforeUnmount(() => {
  clearPreviewUrls()
  window.removeEventListener('beforeunload', discardBeforeUnload)
})
</script>

<style scoped>
.mobile-inbox { box-sizing: border-box; width: min(100%, 720px); min-height: 100vh; margin: 0 auto; padding: calc(16px + env(safe-area-inset-top)) 16px calc(32px + env(safe-area-inset-bottom)); }
.inbox-header { padding: 2px 3px 12px; }
.back-link { display: inline-flex; align-items: center; min-height: 44px; margin-bottom: 12px; color: var(--journey-green-dark); font-size: 14px; font-weight: 650; text-decoration: none; }
.back-link:hover { text-decoration: underline; }
.eyebrow { margin: 0 0 5px; color: var(--journey-muted); font-size: 11px; letter-spacing: .12em; }
.inbox-header h1 { margin: 0; color: var(--journey-ink); font: 700 27px/1.25 var(--journey-serif); }
.inbox-intro, .section-copy { margin: 8px 0 0; color: var(--journey-muted); font-size: 12px; line-height: 1.65; }
.connection-note { display: flex; align-items: center; gap: 10px; margin-top: 14px; padding: 11px 12px; border: 1px solid #e6dcc8; border-radius: 13px; background: #f8f1e3; }
.connection-note.connected { border-color: rgba(63, 102, 90, .2); background: #edf3ed; }
.connection-dot { flex: 0 0 9px; width: 9px; height: 9px; border-radius: 50%; background: #a77838; }
.connection-note.connected .connection-dot { background: var(--journey-green); box-shadow: 0 0 0 3px rgba(63, 102, 90, .12); }
.connection-note > div { min-width: 0; }
.connection-note strong { font-size: 12px; }
.connection-note p { margin: 3px 0 0; color: #62695f; font-size: 11px; line-height: 1.5; }
.connection-home-link { flex: 0 0 auto; margin-left: auto; color: var(--journey-green-dark); font-size: 12px; font-weight: 650; }
.page-message { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin: 9px 0 0; padding: 11px 12px; border-radius: 11px; font-size: 12px; line-height: 1.6; }
.page-message.success { color: #285646; background: #eaf3ed; }
.page-message.warning, .page-message.info { color: #665b46; background: #f6f1e5; }
.page-message.error { color: #8c4334; background: #fbede8; }
.inline-action { flex: 0 0 auto; min-height: 36px; padding: 0 9px; border: 1px solid rgba(135, 80, 60, .28); border-radius: 9px; color: #874a38; background: transparent; font: inherit; font-size: 11px; font-weight: 650; }
.inbox-card { margin-top: 13px; padding: 17px; border: 1px solid rgba(128, 111, 89, .18); border-radius: 18px; background: var(--journey-card); box-shadow: var(--journey-shadow); }
.section-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.section-heading h2, .section-heading h3 { margin: 0; color: var(--journey-ink); font: 700 19px/1.3 var(--journey-serif); }
.section-heading h3 { font-size: 17px; }
.local-only-pill, .draft-count, .delivery-pill { flex: 0 0 auto; padding: 6px 9px; border-radius: 999px; color: #57685e; background: #edf1e9; font-size: 10px; }
.draft-count { display: grid; place-items: center; min-width: 26px; padding: 0; height: 26px; color: #696e65; background: #f0ede5; font-size: 12px; }
.delivery-local { color: #58675d; background: #edf1e9; }
.delivery-unconfirmed { color: #7b5b25; background: #f8f0dc; }
.delivery-received { color: #285646; background: #e2eee7; }
.capture-mode { display: grid; grid-template-columns: 1fr 1fr; gap: 7px; margin-top: 15px; padding: 4px; border-radius: 13px; background: #f1eee7; }
.capture-mode button { min-height: 41px; padding: 7px 9px; border: 0; border-radius: 10px; color: #667067; background: transparent; font: inherit; font-size: 12px; font-weight: 600; }
.capture-mode button.selected { color: var(--journey-green-dark); background: #fffefa; box-shadow: 0 2px 7px rgba(49, 61, 54, .08); }
.capture-form, .submission-form { display: grid; gap: 8px; margin-top: 14px; }
.field-label { margin-top: 5px; color: #505b54; font-size: 12px; font-weight: 650; }
.capture-form textarea, .capture-form input:not([type=file]), .capture-form select, .submission-form textarea, .submission-form input, .submission-form select { box-sizing: border-box; width: 100%; min-height: 45px; padding: 10px 12px; border: 1px solid #d7d1c6; border-radius: 11px; color: var(--journey-ink); background: #fffefa; font: inherit; font-size: 14px; outline: none; }
.capture-form textarea, .submission-form textarea { min-height: 115px; resize: vertical; line-height: 1.6; }
.capture-form input:focus, .capture-form select:focus, .capture-form textarea:focus, .submission-form input:focus, .submission-form select:focus, .submission-form textarea:focus { border-color: var(--journey-green); box-shadow: 0 0 0 3px rgba(63, 102, 90, .11); }
.capture-form input::placeholder, .capture-form textarea::placeholder, .submission-form input::placeholder, .submission-form textarea::placeholder { color: #a5a197; }
.field-hint { margin: -2px 0 2px; color: var(--journey-muted); font-size: 10px; line-height: 1.55; }
.file-input { position: absolute; width: 1px; height: 1px; opacity: 0; overflow: hidden; clip: rect(0, 0, 0, 0); }
.image-picker { display: flex; align-items: center; gap: 10px; min-height: 68px; padding: 10px; border: 1px dashed rgba(63, 102, 90, .4); border-radius: 14px; background: rgba(63, 102, 90, .045); outline: none; }
.image-picker:focus { border-color: var(--journey-green); box-shadow: 0 0 0 3px rgba(63, 102, 90, .1); }
.picker-mark, .file-mark, .draft-mark, .empty-mark { display: grid; flex: 0 0 34px; place-items: center; width: 34px; height: 34px; border-radius: 11px; color: var(--journey-green-dark); background: #e9efe8; font: 700 14px/1 var(--journey-serif); }
.picker-copy { min-width: 0; }
.picker-copy strong { display: block; font-size: 12px; }
.picker-copy p { margin: 3px 0 0; color: var(--journey-muted); font-size: 10px; line-height: 1.45; }
.picker-button { display: inline-flex; align-items: center; justify-content: center; flex: 0 0 auto; min-height: 38px; margin-left: auto; padding: 0 10px; border: 1px solid rgba(63, 102, 90, .35); border-radius: 10px; color: var(--journey-green-dark); font-size: 11px; font-weight: 650; cursor: pointer; }
.picker-button:hover { background: #edf3ed; }
.selected-files { display: grid; gap: 7px; margin-top: 3px; }
.selected-file { display: flex; align-items: center; gap: 8px; padding: 8px; border: 1px solid #eee8de; border-radius: 11px; background: #fffefa; }
.file-mark { flex-basis: 29px; width: 29px; height: 29px; border-radius: 9px; font-size: 11px; }
.file-copy { min-width: 0; display: grid; gap: 3px; }
.file-copy strong { overflow: hidden; font-size: 11px; text-overflow: ellipsis; white-space: nowrap; }
.file-copy small { color: var(--journey-muted); font-size: 10px; }
.remove-file { flex: 0 0 auto; min-height: 34px; margin-left: auto; padding: 0 8px; border: 1px solid #e5c9bf; border-radius: 9px; color: #8c4334; background: transparent; font: inherit; font-size: 10px; }
.form-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.primary-action, .secondary-action, .danger-action { display: inline-flex; align-items: center; justify-content: center; min-height: 44px; padding: 0 13px; border: 1px solid #cfc8bb; border-radius: 11px; color: var(--journey-green-dark); background: transparent; font: inherit; font-size: 12px; font-weight: 650; cursor: pointer; }
.primary-action { color: white; border-color: var(--journey-green); background: var(--journey-green); }
.primary-action:hover:not(:disabled) { color: white; background: var(--journey-green-dark); }
.primary-action:disabled, .secondary-action:disabled, .danger-action:disabled { opacity: .5; cursor: not-allowed; }
.inline-error, .inline-warning { margin: 8px 0 0; padding: 10px 11px; border-radius: 10px; font-size: 11px; line-height: 1.6; }
.inline-error { color: #8c4334; background: #fbede8; }
.inline-warning { color: #735d30; background: #f8f0dc; }
.draft-list-card { margin-bottom: 13px; }
.loading-copy { margin: 12px 0 0; color: var(--journey-muted); font-size: 12px; }
.draft-list { display: grid; gap: 8px; margin-top: 13px; }
.draft-row { display: flex; align-items: center; gap: 9px; width: 100%; min-height: 58px; padding: 9px; border: 1px solid #e7e0d4; border-radius: 13px; color: var(--journey-ink); background: #fffefa; text-align: left; font: inherit; cursor: pointer; }
.draft-row.active { border-color: rgba(63, 102, 90, .6); background: #f3f6f0; }
.draft-row:hover { border-color: rgba(63, 102, 90, .45); }
.draft-copy { min-width: 0; display: grid; flex: 1 1 auto; gap: 4px; }
.draft-copy strong { overflow: hidden; font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
.draft-copy small { overflow: hidden; color: var(--journey-muted); font-size: 10px; text-overflow: ellipsis; white-space: nowrap; }
.draft-mark { flex-basis: 30px; width: 30px; height: 30px; }
.delivery-pill { font-size: 9px; }
.empty-drafts { display: grid; justify-items: center; padding: 24px 12px 8px; text-align: center; }
.empty-mark { width: 44px; height: 44px; border-radius: 14px; font-size: 18px; }
.empty-drafts strong { margin-top: 10px; font-size: 13px; }
.empty-drafts p { max-width: 350px; margin: 6px 0 0; color: var(--journey-muted); font-size: 11px; line-height: 1.6; }
.selected-draft-card { margin-bottom: 14px; }
.draft-detail-heading small { display: block; margin-top: 5px; color: var(--journey-muted); font-size: 10px; }
.saved-text { margin-top: 13px; padding: 12px; border-radius: 12px; color: #37443d; background: #f7f3ea; font-size: 13px; line-height: 1.7; white-space: pre-wrap; overflow-wrap: anywhere; }
.saved-images { display: grid; gap: 10px; margin-top: 13px; }
.saved-image { min-width: 0; margin: 0; overflow: hidden; border: 1px solid #eee8de; border-radius: 13px; background: #f7f3ea; }
.saved-image img { display: block; width: 100%; max-height: 430px; object-fit: contain; background: #f0ede5; }
.saved-image figcaption { padding: 8px 10px; color: var(--journey-muted); font-size: 10px; }
.image-unavailable { display: grid; place-items: center; min-height: 110px; color: var(--journey-muted); font-size: 11px; }
.receipt-panel, .uncertain-panel, .fixed-submission { display: flex; align-items: flex-start; gap: 9px; margin-top: 13px; padding: 11px; border-radius: 12px; }
.receipt-panel { border: 1px solid rgba(63, 102, 90, .18); color: #285646; background: #edf4ee; }
.receipt-symbol { display: grid; flex: 0 0 25px; place-items: center; width: 25px; height: 25px; border-radius: 50%; color: white; background: var(--journey-green); font-size: 13px; font-weight: 700; }
.receipt-panel strong, .fixed-submission strong { font-size: 12px; }
.receipt-panel p, .fixed-submission p { margin: 4px 0 0; color: #506156; font-size: 10px; line-height: 1.6; }
.uncertain-panel, .stale-panel, .rejected-panel { margin: 13px 0 0; padding: 11px; border: 1px solid #e9d9b8; border-radius: 12px; color: #765b27; background: #faf4e4; font-size: 11px; line-height: 1.65; }
.stale-submission { border: 1px solid #e9d9b8; background: #faf4e4; }
.processing-panel { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 14px; padding: 13px 0; border-top: 1px solid #eee8de; border-bottom: 1px solid #eee8de; }
.processing-panel h3, .submit-panel h3 { margin: 0; color: var(--journey-ink); font: 700 16px/1.35 var(--journey-serif); }
.processing-state { margin: 6px 0 0; color: #45534a; font-size: 11px; line-height: 1.6; }
.processing-panel small { display: block; margin-top: 4px; color: var(--journey-muted); font-size: 9px; }
.submit-panel { margin-top: 15px; padding-top: 15px; border-top: 1px solid #eee8de; }
.submit-panel .section-copy { margin-bottom: 10px; }
.options-action { width: 100%; margin-top: 4px; }
.connection-required { margin: 8px 0 0; padding: 10px; border-radius: 10px; color: #735d30; background: #f8f0dc; font-size: 10px; line-height: 1.6; }
.submission-form { margin-top: 13px; }
.default-captured-note { padding: 8px 9px; border-radius: 9px; color: #735d30; background: #f8f0dc; }
.submission-caution { margin: 4px 0; color: #6f766f; font-size: 10px; line-height: 1.6; }
.submit-action, .retry-action { width: 100%; margin-top: 3px; }
.fixed-submission { display: block; color: #665b46; background: #f7f2e6; }
.fixed-submission small { display: block; margin-top: 5px; color: var(--journey-muted); font-size: 10px; line-height: 1.5; }
.draft-actions { display: grid; justify-items: start; gap: 6px; margin-top: 14px; }
.danger-action { min-height: 40px; color: #8c4334; border-color: #e5c9bf; }
.draft-actions small { color: var(--journey-muted); font-size: 9px; line-height: 1.5; }
@media (max-width: 420px) {
  .mobile-inbox { padding-right: 11px; padding-left: 11px; }
  .inbox-card { padding: 14px; }
  .connection-note { align-items: flex-start; flex-wrap: wrap; }
  .connection-home-link { margin-left: 19px; }
  .image-picker { flex-wrap: wrap; }
  .picker-button { margin-left: 43px; }
  .processing-panel { align-items: flex-start; flex-direction: column; }
  .processing-panel .secondary-action { width: 100%; }
  .page-message { align-items: flex-start; flex-direction: column; }
}
</style>
