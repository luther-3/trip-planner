export type InboxPurposeHint = 'knowledge' | 'hotel' | 'undecided'
export type InboxInputType = 'text' | 'images'
export type InboxMimeType = 'image/jpeg' | 'image/png' | 'image/webp'
export type InboxSubmissionPurpose = 'knowledge_text' | 'knowledge_images' | 'hotel_list'
export type InboxTargetKind = 'knowledge_item' | 'hotel_list_batch'
export type InboxProcessingState =
  | 'queued'
  | 'processing'
  | 'needs_review'
  | 'succeeded'
  | 'failed'
  | 'deleted'
  | 'unknown'
export type InboxDeliveryState = 'local' | 'unconfirmed' | 'received'

export interface InboxImageMeta {
  asset_id: string
  sha256: string
  byte_size: number
  mime_type: InboxMimeType
  pixel_width: number
  pixel_height: number
}

/** Immutable user content. Purpose is only a capture-time hint until submission. */
export interface Draft {
  schema_version: 1
  draft_id: string
  created_at: string
  purpose_hint: InboxPurposeHint
  input_type: InboxInputType
  text: string | null
  city_hint: string | null
  images: InboxImageMeta[]
}

export interface DraftWire {
  schema_version: 1
  payload_json: string
  payload_sha256: string
}

export interface StoredDraftRecord {
  storage_schema_version: 1
  saved_at: string
  wire: DraftWire
}

export interface KnowledgeSubmissionSelection {
  purpose: 'knowledge_text' | 'knowledge_images'
  knowledge: {
    city_hint: string | null
    source_url: string | null
    user_note: string | null
  }
}

export interface HotelSubmissionSelection {
  purpose: 'hotel_list'
  hotel: {
    session_id: string
    trip_id: string
    trip_version_id: string
    plan_hash: string
    area_id: string
    context_hash: string
    source_platform: 'ctrip' | 'meituan' | 'fliggy'
    captured_at: string
  }
}

/** Explicit target chosen by the user; purpose_hint never chooses this implicitly. */
export type SubmissionSelection = KnowledgeSubmissionSelection | HotelSubmissionSelection

export interface SubmissionManifest {
  schema_version: 1
  draft_id: string
  server_id: string
  purpose: InboxSubmissionPurpose
  created_at: string
  text: string | null
  images: InboxImageMeta[]
  knowledge: KnowledgeSubmissionSelection['knowledge'] | null
  hotel: HotelSubmissionSelection['hotel'] | null
}

export interface StoredSubmissionRecord {
  storage_schema_version: 1
  saved_at: string
  sequence: number
  server_id: string
  manifest_json: string
  manifest_sha256: string
}

export interface StoredInboxSubmissionOutcomeRecord {
  storage_schema_version: 1
  saved_at: string
  sequence: number
  draft_id: string
  server_id: string
  manifest_sha256: string
  resolution: 'context_stale' | 'rejected'
}

export interface InboxReceipt {
  schema_version: 1
  receipt_id: string
  server_id: string
  draft_id: string
  manifest_sha256: string
  purpose: InboxSubmissionPurpose
  target_kind: InboxTargetKind
  target_id: string
  initial_job_id: string
  received_at: string
  status: 'received'
}

export interface StoredInboxReceiptRecord {
  storage_schema_version: 1
  saved_at: string
  receipt: InboxReceipt
}

export interface InboxDraftStatus {
  schema_version: 1
  receipt: InboxReceipt
  checked_at: string
  processing_state: InboxProcessingState
  message: string
}

export interface StoredInboxStatusRecord {
  storage_schema_version: 1
  saved_at: string
  status: InboxDraftStatus
}

export interface InboxImageLimits {
  max_count: number
  max_bytes: number
  max_pixels: number
  max_total_bytes: number
}

export interface InboxHotelTarget {
  session_id: string
  trip_id: string
  trip_version_id: string
  plan_hash: string
  area_id: string
  context_hash: string
  city: string
  area_name: string
  strategy_label: string
}

export interface InboxOptions {
  schema_version: 1
  server_id: string
  knowledge_images_enabled: boolean
  hotel_images_enabled: boolean
  knowledge_limits: InboxImageLimits
  hotel_limits: InboxImageLimits
  hotel_targets: InboxHotelTarget[]
}

export interface InboxSubmissionRequest {
  schema_version: 1
  manifest_json: string
  manifest_sha256: string
  images: Array<{ asset_id: string; data_base64: string }>
}

export interface DraftView {
  draft: Draft
  receipt: InboxReceipt | null
  status: InboxDraftStatus | null
  submission: SubmissionManifest | null
  /** Derived only from a persisted, matching server refusal; never stored in Draft. */
  submission_outcome: 'context_stale' | 'rejected' | null
  delivery: InboxDeliveryState
  read_only: boolean
  warning: string | null
}

export interface CreateTextDraftInput {
  text: string
  purpose_hint?: InboxPurposeHint
  city_hint?: string | null
}

export interface CreateImageDraftInput {
  files: File[]
  purpose_hint?: InboxPurposeHint
  city_hint?: string | null
}

export interface InboxDraftScanResult {
  drafts: DraftView[]
  invalid_count: number
}

export interface InboxDeletionRecord {
  storage_schema_version: 1
  saved_at: string
  draft_id: string
  deleted_at: string
}

export interface InboxStore {
  createDraft(draft: Draft, assets: ReadonlyMap<string, Blob>): Promise<StoredDraftRecord>
  listDrafts(): Promise<InboxDraftScanResult>
  readDraft(draftId: string): Promise<StoredDraftRecord | null>
  readDraftImage(draftId: string, assetId: string): Promise<Blob>
  readDraftImageBytes(draftId: string, assetId: string): Promise<Uint8Array>
  readSubmission(draftId: string): Promise<StoredSubmissionRecord | null>
  saveSubmission(record: StoredSubmissionRecord): Promise<StoredSubmissionRecord>
  readSubmissionOutcome(draftId: string, serverId: string, manifestSha256: string): Promise<StoredInboxSubmissionOutcomeRecord | null>
  saveSubmissionOutcome(record: StoredInboxSubmissionOutcomeRecord): Promise<StoredInboxSubmissionOutcomeRecord>
  saveReceipt(record: StoredInboxReceiptRecord): Promise<StoredInboxReceiptRecord>
  readReceipt(draftId: string, serverId: string): Promise<StoredInboxReceiptRecord | null>
  saveStatus(record: StoredInboxStatusRecord): Promise<StoredInboxStatusRecord>
  readStatus(draftId: string, serverId: string, manifestSha256: string): Promise<StoredInboxStatusRecord | null>
  deleteDraft(record: InboxDeletionRecord): Promise<void>
  /** Strict M4 enumeration of all live drafts, original bytes, histories and tombstones. */
  exportAll(budget: import('./backup-types').PersonalBackupExportBudget): Promise<InboxPortableRecords>
  /** M4-only exact append; the caller has already validated and persisted the current package. */
  restoreDraft(record: StoredDraftRecord, assets: ReadonlyMap<string, Uint8Array>, permit: import('./backup-types').BackupRestorePermit): Promise<StoredDraftRecord>
  restoreSubmission(record: StoredSubmissionRecord, permit: import('./backup-types').BackupRestorePermit): Promise<StoredSubmissionRecord>
  restoreOutcome(record: StoredInboxSubmissionOutcomeRecord, permit: import('./backup-types').BackupRestorePermit): Promise<StoredInboxSubmissionOutcomeRecord>
  restoreReceipt(record: StoredInboxReceiptRecord, permit: import('./backup-types').BackupRestorePermit): Promise<StoredInboxReceiptRecord>
  restoreStatus(record: StoredInboxStatusRecord, permit: import('./backup-types').BackupRestorePermit): Promise<StoredInboxStatusRecord>
  restoreDeletion(record: InboxDeletionRecord, permit: import('./backup-types').BackupRestorePermit): Promise<InboxDeletionRecord>
}

export interface InboxPortableAssetBytes {
  draft_id: string
  asset_id: string
  bytes: Uint8Array
}

export interface InboxPortableRecords {
  drafts: StoredDraftRecord[]
  assets: InboxPortableAssetBytes[]
  submissions: StoredSubmissionRecord[]
  outcomes: StoredInboxSubmissionOutcomeRecord[]
  receipts: StoredInboxReceiptRecord[]
  statuses: StoredInboxStatusRecord[]
  deletions: InboxDeletionRecord[]
}

export interface InboxConnectionContext {
  server_id: string
  isSessionCurrent: () => boolean
  getOptions(): Promise<InboxOptions>
  submitDraft(draftId: string, request: InboxSubmissionRequest): Promise<InboxReceipt>
  getReceipt(draftId: string): Promise<InboxReceipt>
  getStatus(draftId: string): Promise<InboxDraftStatus>
}
