<template>
  <main class="mobile-backup" data-testid="mobile-backup">
    <header class="backup-heading">
      <router-link v-if="canLeaveBackup" class="back-link" to="/mobile">‹ 返回行旅计划</router-link>
      <p v-else class="back-locked" data-testid="backup-navigation-locked">恢复尚未完成，普通页面暂不可离开</p>
      <p class="eyebrow">个人资料 · 离线换机</p>
      <h1>备份与恢复</h1>
      <p class="subtitle">备份文件由你保存和选择；本页不会连接电脑或访问网络。</p>
    </header>

    <section class="privacy-note" aria-label="备份隐私说明" data-testid="backup-privacy-note">
      <span aria-hidden="true">!</span>
      <div>
        <strong>备份含私人数据，且未加密</strong>
        <p>文件可能包含行程、个人记录、收件箱文字和原始图片。请只保存到你信任的位置，不要把它当作加密文件。</p>
      </div>
    </section>

    <a-alert
      v-if="stateError"
      class="state-error"
      type="error"
      show-icon
      message="无法确认本机是否有未完成恢复"
      description="为保护现有资料，当前不会开始导出、导入或放行普通页面。请重试读取恢复状态。"
      data-testid="backup-state-error"
    />
    <div v-if="stateError" class="state-retry-row">
      <button class="text-action" type="button" :disabled="busy" @click="refreshState">重新读取状态</button>
    </div>
    <p v-if="!stateReady && !stateError" class="state-loading" role="status" aria-live="polite">正在读取本机恢复状态…</p>

    <template v-if="stateReady">
      <a-alert
        v-if="state?.pending || state?.restoring || state?.recovery_required"
        class="pending-alert"
        type="warning"
        show-icon
        :message="state?.recovery_required ? '恢复日志中断，已保留可验证状态' : '检测到未完成的换机恢复'"
        :description="state?.pending ? '请继续同一个备份包；恢复期间不能进入其他本机资料页面，也不会覆盖已有内容。' : '请重新选择原备份文件以协助恢复状态；在状态确认前不会放行普通页面。'"
        data-testid="backup-pending-alert"
      />

      <section class="backup-card" aria-labelledby="export-title">
        <div class="section-heading">
          <div>
            <p class="eyebrow">从这台设备导出</p>
            <h2 id="export-title">创建备份文件</h2>
          </div>
          <span class="section-mark" aria-hidden="true">出</span>
        </div>
        <p class="section-copy">将本机已提交的行程、个人记录、资料收件箱历史和原图打包为一个 JSON 文件。超过格式上限时会整包拒绝，不会悄悄省略旧资料。</p>
        <button
          class="primary-action"
          type="button"
          data-testid="create-personal-backup"
          :disabled="!canExport"
          @click="createBackup"
        >
          {{ busy && operation === 'export' ? '正在校验并生成…' : nativePlatform ? '选择系统保存位置' : '下载备份文件' }}
        </button>
        <p v-if="exportMessage" class="inline-message" :class="exportKind" role="status" aria-live="polite" data-testid="backup-export-status">
          {{ exportMessage }}
        </p>
      </section>

      <section class="backup-card" aria-labelledby="import-title">
        <div class="section-heading">
          <div>
            <p class="eyebrow">在这台设备离线恢复</p>
            <h2 id="import-title">选择备份文件</h2>
          </div>
          <span class="section-mark import-mark" aria-hidden="true">入</span>
        </div>
        <p class="section-copy">先完整校验并预览，再由你明确确认写入。只接受空设备、完全相同资料或同一份未完成备份；不会合并或覆盖不同资料。</p>
        <label class="file-picker" for="personal-backup-file">
          <span class="file-picker-label">{{ selectedFile ? `已选择：${selectedFile.name}` : state?.recovery_required && !state?.pending ? '重新选择原备份文件以协助恢复' : state?.pending ? '重新选择同一个备份文件' : '从设备中选择备份文件' }}</span>
          <input
            id="personal-backup-file"
            type="file"
            accept=".tripbackup.json,.json,application/json"
            data-testid="personal-backup-file"
            :disabled="!canChooseFile"
            @change="selectFile"
          />
        </label>
        <p class="file-hint">支持 `.json` / `.tripbackup.json`，原始文件最大 64 MiB。选择文件只做本机校验，不会立即写入。</p>

        <div v-if="inspectMessage" class="inline-message error" role="alert" data-testid="backup-inspect-error">
          {{ inspectMessage }}
        </div>

        <section v-if="preview" class="preview-panel" aria-labelledby="preview-title" data-testid="backup-preview">
          <h3 id="preview-title">文件校验与内容预览</h3>
          <p class="preview-meta">创建于 {{ formatDate(preview.created_at) }} · {{ formatBytes(preview.file_size) }} · {{ preview.trip_count }} 个行程</p>
          <dl class="count-grid">
            <div><dt>行程快照</dt><dd>{{ preview.counts.snapshots }}</dd></div>
            <div><dt>个人记录版本 / 回执</dt><dd>{{ preview.counts.notebook_revisions }} / {{ preview.counts.notebook_receipts }}</dd></div>
            <div><dt>资料草稿 / 原图</dt><dd>{{ preview.counts.drafts }} / {{ preview.counts.assets }}</dd></div>
            <div><dt>提交意图 / 接收回执</dt><dd>{{ preview.counts.submissions }} / {{ preview.counts.inbox_receipts }}</dd></div>
            <div><dt>提交结果 / 状态 / 删除标记</dt><dd>{{ preview.counts.outcomes }} / {{ preview.counts.statuses }} / {{ preview.counts.deletions }}</dd></div>
            <div><dt>原图字节</dt><dd>{{ formatBytes(preview.counts.original_image_bytes) }}</dd></div>
          </dl>
          <a-alert
            v-if="preview.target_state === 'nonempty_conflict' || selectedPackageConflictsPending"
            type="error"
            show-icon
            :message="selectedPackageConflictsPending ? '当前恢复绑定了另一份备份' : '本机已有不同资料，不能覆盖或合并'"
            description="没有写入任何资料。请回到原恢复包继续，或在另一台空设备上恢复。"
            data-testid="backup-import-conflict"
          />
          <a-alert
            v-else-if="preview.target_state === 'identical'"
            type="success"
            show-icon
            message="无需覆盖本机资料"
            description="这份备份可能已恢复过，或当前资料与之相同。确认后不会回退后续编辑，也不会覆盖现有内容。"
            data-testid="backup-import-identical"
          />
          <a-alert
            v-else-if="preview.target_state === 'has_pending'"
            type="warning"
            show-icon
            message="可继续这份未完成恢复"
            description="确认后将按原备份身份幂等接续，并逐项读回；不会创建新的资料身份。"
            data-testid="backup-import-resume-preview"
          />
          <a-alert
            v-else
            type="info"
            show-icon
            message="预览完成，尚未写入本机"
            description="请确认这是你信任的个人备份文件。"
            data-testid="backup-import-empty"
          />
          <label class="confirm-row" :class="{ disabled: !canConfirmImport }">
            <input v-model="confirmed" type="checkbox" data-testid="confirm-backup-restore" :disabled="!canConfirmImport" />
            <span>我确认将此个人备份恢复到本机，并理解文件未加密。</span>
          </label>
          <button
            class="primary-action restore-action"
            type="button"
            data-testid="restore-personal-backup"
            :disabled="!canRestore"
            @click="restoreSelectedFile"
          >
            {{ busy && operation === 'restore' ? '正在恢复并逐项核对…' : preview.target_state === 'identical' ? '确认并完成无损核对' : '确认恢复到本机' }}
          </button>
        </section>

        <section v-if="state?.pending || state?.restoring || state?.recovery_required" class="resume-panel" aria-labelledby="resume-title" data-testid="backup-resume-panel">
          <h3 id="resume-title">继续未完成恢复</h3>
          <p v-if="state?.pending">备份身份：<code>{{ state.pending.backup_id }}</code></p>
          <p v-else>本机发现可恢复日志状态，但无法安全确认原备份身份。请重新选择你之前确认的同一个文件；不会写入不同目标。</p>
          <p v-if="state?.pending">当前阶段：{{ phaseLabel(state?.pending?.phase || '') }}。如果私有暂存不可用，请在上方重新选择完全相同的备份文件。</p>
          <div class="resume-actions">
            <button v-if="state?.pending" class="primary-action" type="button" data-testid="resume-staged-backup" :disabled="busy || !stateReady || isRestoring" @click="resumeStagedImport">
              {{ busy && operation === 'resume' ? '正在接续并核对…' : '继续已暂存的备份' }}
            </button>
            <button
              v-if="state?.pending?.phase === 'staged' && !isRestoring"
              class="secondary-action"
              type="button"
              data-testid="cancel-staged-backup"
              :disabled="busy"
              @click="cancelStagedImport"
            >
              取消尚未写入的恢复
            </button>
          </div>
        </section>

        <p v-if="importMessage" class="inline-message" :class="importKind" role="status" aria-live="polite" data-testid="backup-import-status">
          {{ importMessage }}
        </p>
      </section>
    </template>
  </main>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Capacitor } from '@capacitor/core'
import { personalBackupService } from '@/mobile/backup-service'
import { exportNativeBackupFile } from '@/mobile/backup-files'
import type { PersonalBackupImportPreview, PersonalBackupServiceState } from '@/mobile/backup-types'

const MAX_BACKUP_BYTES = 64 * 1024 * 1024
const nativePlatform = Capacitor.isNativePlatform()
const state = ref<PersonalBackupServiceState | null>(null)
const stateReady = ref(false)
const stateError = ref(false)
const selectedFile = ref<File | null>(null)
const preview = ref<PersonalBackupImportPreview | null>(null)
const inspectMessage = ref('')
const confirmed = ref(false)
const busy = ref(false)
const operation = ref<'export' | 'inspect' | 'restore' | 'resume' | 'cancel' | null>(null)
const exportMessage = ref('')
const exportKind = ref<'success' | 'error' | 'info'>('info')
const importMessage = ref('')
const importKind = ref<'success' | 'error' | 'info'>('info')
let revokeTimer: number | undefined
let activeExportUrl: string | null = null

const hasPending = computed(() => !!state.value?.pending || !!state.value?.restoring || !!state.value?.recovery_required)
const isRestoring = computed(() => !!state.value?.restoring)
const canLeaveBackup = computed(() => stateReady.value && !stateError.value && !hasPending.value && !busy.value)
const canChooseFile = computed(() => stateReady.value && !state.value?.restoring && !busy.value)
const canExport = computed(() => stateReady.value && !stateError.value && !hasPending.value && !busy.value)
const selectedPackageConflictsPending = computed(() => {
  if (!state.value?.pending || !preview.value) return false
  return state.value.pending.backup_id !== preview.value.backup_id || state.value.pending.payload_sha256 !== preview.value.payload_sha256
})
const canConfirmImport = computed(() => {
  if (!stateReady.value || stateError.value || state.value?.restoring || busy.value || !selectedFile.value || !preview.value) return false
  if (preview.value.target_state === 'nonempty_conflict' || selectedPackageConflictsPending.value) return false
  if (preview.value.target_state === 'has_pending') {
    return !!state.value?.pending && !selectedPackageConflictsPending.value
  }
  return true
})
const canRestore = computed(() => canConfirmImport.value && confirmed.value)

onMounted(() => void refreshState())
onBeforeUnmount(() => {
  if (revokeTimer !== undefined) window.clearTimeout(revokeTimer)
  if (activeExportUrl) URL.revokeObjectURL(activeExportUrl)
})

async function refreshState(): Promise<void> {
  stateReady.value = false
  stateError.value = false
  try {
    state.value = await personalBackupService.getState()
    stateReady.value = true
  } catch {
    state.value = null
    stateError.value = true
  }
}

async function createBackup(): Promise<void> {
  if (!canExport.value) return
  busy.value = true
  operation.value = 'export'
  exportMessage.value = ''
  try {
    const artifact = await personalBackupService.createBackup()
    if (nativePlatform) {
      let nativeResult: Awaited<ReturnType<typeof exportNativeBackupFile>> | null = null
      let bridgeError: unknown = null
      let cleanupFailed = false
      try {
        if (artifact.browser_blob !== null) throw new Error('Invalid export mode')
        nativeResult = await exportNativeBackupFile({
          cacheFileName: artifact.file_name,
          expectedByteSize: artifact.byte_size,
          expectedSha256: artifact.file_sha256
        })
      } catch (error) {
        bridgeError = error
      } finally {
        try { await personalBackupService.cleanupExport(artifact.file_name) }
        catch { cleanupFailed = true }
      }
      if (bridgeError) {
        if (cleanupFailed) {
          exportKind.value = 'error'
          exportMessage.value = '系统另存未能完成，且本机临时备份文件清理未确认。原有行程和资料没有被覆盖；请重试并检查本机存储。'
        } else {
          throw bridgeError
        }
      } else if (cleanupFailed) {
        exportKind.value = 'error'
        exportMessage.value = nativeResult?.cancelled
          ? '已取消系统保存；原有资料未更改，但临时备份缓存清理未确认。'
          : '系统已完成文件保存操作，但本机临时缓存清理未确认；请在本机存储可用后重试清理。'
      } else if (nativeResult?.cancelled) {
        exportKind.value = 'info'
        exportMessage.value = '已取消系统保存；本机资料和备份内容均未更改。'
      } else {
        exportKind.value = 'success'
        exportMessage.value = '系统已完成文件保存操作。是否同步到云盘或其他位置，由你在系统文件应用中确认。'
      }
    } else {
      if (!(artifact.browser_blob instanceof Blob)) throw new Error('Invalid browser export')
      const objectUrl = URL.createObjectURL(artifact.browser_blob)
      const downloadLink = document.createElement('a')
      downloadLink.href = objectUrl
      downloadLink.download = artifact.file_name
      downloadLink.style.display = 'none'
      document.body.appendChild(downloadLink)
      downloadLink.click()
      downloadLink.remove()
      if (revokeTimer !== undefined) window.clearTimeout(revokeTimer)
      if (activeExportUrl) URL.revokeObjectURL(activeExportUrl)
      activeExportUrl = objectUrl
      revokeTimer = window.setTimeout(() => {
        URL.revokeObjectURL(objectUrl)
        if (activeExportUrl === objectUrl) activeExportUrl = null
        revokeTimer = undefined
      }, 60_000)
      exportKind.value = 'success'
      exportMessage.value = '已请求浏览器下载备份文件；请在浏览器下载列表确认保存位置。'
    }
  } catch (error) {
    exportKind.value = 'error'
    exportMessage.value = backupErrorMessage(error, 'export')
  } finally {
    busy.value = false
    operation.value = null
  }
}

async function selectFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  // Keep the File object while resetting the native control so reselecting the
  // exact same package after an interruption dispatches another change event.
  input.value = ''
  selectedFile.value = file
  preview.value = null
  confirmed.value = false
  inspectMessage.value = ''
  importMessage.value = ''
  if (!file) return
  if (file.size > MAX_BACKUP_BYTES) {
    selectedFile.value = null
    inspectMessage.value = '备份文件超过 64 MiB 上限；未读取或写入任何本机资料。'
    return
  }
  busy.value = true
  operation.value = 'inspect'
  try {
    preview.value = await personalBackupService.inspectImport(file)
  } catch (error) {
    selectedFile.value = null
    inspectMessage.value = backupErrorMessage(error, 'inspect')
  } finally {
    busy.value = false
    operation.value = null
  }
}

async function restoreSelectedFile(): Promise<void> {
  const file = selectedFile.value
  const inspected = preview.value
  if (!file || !inspected || !canRestore.value) return
  busy.value = true
  operation.value = 'restore'
  importMessage.value = ''
  try {
    const result = await personalBackupService.restoreImport(file, {
      backup_id: inspected.backup_id,
      payload_sha256: inspected.payload_sha256
    })
    if (result.state === 'restored' && result.receipt) {
      importKind.value = 'success'
      importMessage.value = `本机恢复已确认（完成时间 ${formatDate(result.receipt.restored_at)}）；重复导入不会覆盖后续编辑。`
      selectedFile.value = null
      preview.value = null
      confirmed.value = false
      const input = document.getElementById('personal-backup-file') as HTMLInputElement | null
      if (input) input.value = ''
    } else {
      importKind.value = 'info'
      importMessage.value = '恢复已安全暂存但尚未完成。请继续同一备份，完成逐项读回后才会解锁普通页面。'
    }
    await refreshState()
  } catch (error) {
    importKind.value = 'error'
    importMessage.value = backupErrorMessage(error, 'restore')
    await refreshState()
  } finally {
    busy.value = false
    operation.value = null
  }
}

async function resumeStagedImport(): Promise<void> {
  if (!stateReady.value || busy.value || !hasPending.value) return
  busy.value = true
  operation.value = 'resume'
  importMessage.value = ''
  try {
    const result = await personalBackupService.resumeImport()
    if (result.state === 'restored' && result.receipt) {
      importKind.value = 'success'
      importMessage.value = `本机恢复已确认（完成时间 ${formatDate(result.receipt.restored_at)}）；重复导入不会覆盖后续编辑。`
    } else {
      importKind.value = 'info'
      importMessage.value = '恢复仍未完成；请继续使用这份备份，或重新选择同一个文件修复暂存。'
    }
    await refreshState()
  } catch (error) {
    importKind.value = 'error'
    importMessage.value = backupErrorMessage(error, 'resume')
    await refreshState()
  } finally {
    busy.value = false
    operation.value = null
  }
}

async function cancelStagedImport(): Promise<void> {
  if (state.value?.pending?.phase !== 'staged' || busy.value) return
  busy.value = true
  operation.value = 'cancel'
  try {
    await personalBackupService.cancelImport()
    importKind.value = 'info'
    importMessage.value = '已取消尚未写入资料的恢复；本机原有内容保持不变。'
    selectedFile.value = null
    preview.value = null
    confirmed.value = false
    await refreshState()
  } catch (error) {
    importKind.value = 'error'
    importMessage.value = backupErrorMessage(error, 'cancel')
    await refreshState()
  } finally {
    busy.value = false
    operation.value = null
  }
}

function phaseLabel(phase: string): string {
  return ({ staged: '已安全暂存，尚未确认目标写入', snapshots: '恢复行程快照', notebooks: '恢复个人记录', inbox: '恢复资料收件箱', verify: '逐项读回核对' } as Record<string, string>)[phase] || '等待继续'
}

function backupErrorMessage(error: unknown, operation: 'export' | 'inspect' | 'restore' | 'resume' | 'cancel'): string {
  const code = backupErrorCode(error)
  if (code === 'backup_file_too_large') return '完整备份文件超过 64 MiB 上限，已整包拒绝；没有省略记录或更改本机资料。'
  if (code === 'backup_images_too_large') return '备份中的原图总量超过 32 MiB 上限，已整包拒绝；没有缩小图片、遗漏旧记录或更改本机资料。'
  if (code === 'backup_record_limit') return '完整备份记录数超过允许上限，已整包拒绝；没有截取历史或更改本机资料。'
  if (code === 'backup_unsupported') return '备份格式或版本不受支持；本机资料没有改变，请选择受支持的完整备份。'
  if (code === 'backup_invalid') return '备份文件或其中记录未通过完整性校验；本机资料没有改变，请重新选择可信的完整文件。'
  if (code === 'backup_conflict') return '本机已有不同资料，或当前恢复绑定了另一份文件；没有覆盖或合并任何内容。'
  if (code === 'backup_pending') return '检测到未完成恢复，只能继续原来的同一份备份；其他文件没有写入。'
  if (code === 'backup_storage') return '本机私有存储暂时不可用；未能确认操作完成，请保持原文件并重试。'
  if (operation === 'export') return '备份未能完成，本机资料没有被删除或覆盖。请检查系统保存位置并重试。'
  if (operation === 'inspect') return '文件校验失败或格式不受支持；本机资料保持不变。请重新选择可信的完整备份文件。'
  if (operation === 'resume') return '暂存文件暂不可继续。请从上方重新选择完全相同的备份文件；不会覆盖本机资料。'
  if (operation === 'cancel') return '当前恢复已开始写入或状态无法确认，不能取消。请继续同一备份完成恢复。'
  return '恢复未完成，本机不会报告成功。请保持原文件并在本页继续同一备份；已有资料不会被覆盖。'
}

function backupErrorCode(error: unknown): string | null {
  if (!error || typeof error !== 'object' || !('code' in error)) return null
  const code = (error as { code?: unknown }).code
  return typeof code === 'string' ? code : null
}

function formatDate(value: string): string {
  const date = new Date(value)
  return Number.isFinite(date.getTime()) ? date.toLocaleString() : '时间未知'
}

function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value < 0) return '大小未知'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KiB`
  return `${(value / (1024 * 1024)).toFixed(1)} MiB`
}
</script>

<style scoped>
.mobile-backup { box-sizing: border-box; width: min(100%, 760px); min-height: 100vh; margin: 0 auto; padding: calc(22px + env(safe-area-inset-top)) 18px calc(30px + env(safe-area-inset-bottom)); }
.backup-heading { padding: 0 0 20px; }
.back-link { display: inline-flex; align-items: center; min-height: 40px; margin-bottom: 14px; color: var(--journey-green-dark); font-size: 14px; font-weight: 650; text-decoration: none; }
.back-locked { display: inline-flex; align-items: center; min-height: 40px; margin: 0 0 14px; color: #80633b; font-size: 13px; }
.eyebrow { margin: 0 0 5px; color: var(--journey-muted); font-size: 11px; letter-spacing: .12em; }
.backup-heading h1 { margin: 0; color: var(--journey-ink); font: 700 27px/1.2 var(--journey-serif); }
.subtitle { margin: 8px 0 0; color: var(--journey-muted); font-size: 13px; line-height: 1.55; }
.privacy-note { display: flex; align-items: flex-start; gap: 12px; padding: 15px; border: 1px solid #e8c9b9; border-radius: 16px; color: #673d2d; background: #fff3ec; }
.privacy-note > span { display: grid; flex: 0 0 25px; place-items: center; width: 25px; height: 25px; border-radius: 50%; color: white; background: var(--journey-terracotta); font-weight: 750; }
.privacy-note strong { display: block; font-size: 14px; }
.privacy-note p { margin: 4px 0 0; font-size: 12px; line-height: 1.6; }
.state-error, .pending-alert { margin-top: 14px; }
.state-loading { margin: 16px 4px; color: var(--journey-muted); font-size: 13px; }
.state-retry-row { display: flex; justify-content: flex-end; margin-top: 8px; }
.backup-card { margin-top: 16px; padding: 19px; border: 1px solid rgba(128, 111, 89, .18); border-radius: 20px; background: var(--journey-card); box-shadow: var(--journey-shadow); }
.section-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.section-heading h2 { margin: 0; font: 700 19px/1.3 var(--journey-serif); }
.section-mark { display: grid; flex: 0 0 36px; place-items: center; width: 36px; height: 36px; border-radius: 12px; color: white; background: var(--journey-green); font: 700 15px/1 var(--journey-serif); }
.import-mark { background: var(--journey-terracotta); }
.section-copy { margin: 12px 0 15px; color: #59635e; font-size: 13px; line-height: 1.7; }
.primary-action, .secondary-action { display: inline-flex; box-sizing: border-box; min-height: 46px; align-items: center; justify-content: center; padding: 0 15px; border: 1px solid var(--journey-green); border-radius: 12px; color: white; background: var(--journey-green); font: inherit; font-size: 14px; font-weight: 650; cursor: pointer; }
.primary-action:hover:not(:disabled) { background: var(--journey-green-dark); }
.primary-action:disabled, .secondary-action:disabled { opacity: .5; cursor: not-allowed; }
.secondary-action { color: var(--journey-green-dark); border-color: rgba(63, 102, 90, .4); background: transparent; }
.file-picker { position: relative; display: grid; gap: 9px; min-height: 64px; padding: 13px; border: 1px dashed rgba(63, 102, 90, .5); border-radius: 13px; color: var(--journey-green-dark); background: rgba(63, 102, 90, .04); font-size: 13px; font-weight: 650; cursor: pointer; }
.file-picker:focus-within { outline: 2px solid rgba(63, 102, 90, .55); outline-offset: 2px; }
.file-picker-label { overflow-wrap: anywhere; }
.file-picker input { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); clip-path: inset(50%); white-space: nowrap; border: 0; }
.file-picker input:disabled { cursor: not-allowed; }
.file-hint { margin: 8px 0 0; color: var(--journey-muted); font-size: 11px; line-height: 1.55; }
.preview-panel, .resume-panel { margin-top: 16px; padding: 15px; border: 1px solid #e7e0d4; border-radius: 15px; background: #fffefa; }
.preview-panel h3, .resume-panel h3 { margin: 0; font: 700 16px/1.4 var(--journey-serif); }
.preview-meta { margin: 5px 0 12px; color: var(--journey-muted); font-size: 11px; line-height: 1.55; overflow-wrap: anywhere; }
.count-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 0 0 13px; }
.count-grid > div { min-width: 0; padding: 10px; border-radius: 11px; background: #f6f2ea; }
.count-grid dt { color: var(--journey-muted); font-size: 10px; line-height: 1.4; }
.count-grid dd { margin: 4px 0 0; color: var(--journey-ink); font-size: 14px; font-weight: 700; overflow-wrap: anywhere; }
.confirm-row { display: flex; align-items: flex-start; gap: 9px; margin: 14px 0 10px; color: #505b54; font-size: 12px; line-height: 1.55; cursor: pointer; }
.confirm-row input { flex: 0 0 18px; width: 18px; height: 18px; margin: 0; accent-color: var(--journey-green); }
.confirm-row.disabled { opacity: .55; cursor: not-allowed; }
.restore-action { width: 100%; }
.resume-panel p { margin: 8px 0 0; color: #59635e; font-size: 12px; line-height: 1.6; overflow-wrap: anywhere; }
.resume-panel code { color: #574d42; word-break: break-all; }
.resume-actions { display: flex; flex-wrap: wrap; gap: 9px; margin-top: 13px; }
.resume-actions button { flex: 1 1 200px; }
.inline-message { margin: 12px 0 0; padding: 11px 12px; border-radius: 11px; font-size: 12px; line-height: 1.6; overflow-wrap: anywhere; }
.inline-message.success { color: #285646; background: #eaf3ed; }
.inline-message.error { color: #8c4334; background: #fbede8; }
.inline-message.info { color: #665b46; background: #f6f1e5; }
.text-action { min-height: 38px; padding: 0 10px; border: 1px solid #cfc8bb; border-radius: 10px; color: #29483f; background: white; font: inherit; font-size: 12px; font-weight: 650; cursor: pointer; }
.text-action:disabled { opacity: .5; }
@media (max-width: 420px) {
  .mobile-backup { padding-right: 12px; padding-left: 12px; }
  .backup-card { padding: 15px; }
  .count-grid { gap: 6px; }
  .count-grid > div { padding: 9px; }
  .resume-actions { display: grid; }
  .resume-actions button { width: 100%; }
}
</style>
