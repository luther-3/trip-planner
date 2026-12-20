import type { InboxDeletionRecord, StoredDraftRecord, StoredInboxReceiptRecord, StoredInboxStatusRecord, StoredInboxSubmissionOutcomeRecord, StoredSubmissionRecord } from './inbox-types'
import type { StoredNotebookRecord, StoredReceiptRecord } from './notebook-types'
import type { StoredSnapshotRecord } from './snapshot-types'

export const PERSONAL_BACKUP_FORMAT = 'trip-planner-personal-backup' as const
export const PERSONAL_BACKUP_SCHEMA_VERSION = 1 as const

export interface PersonalBackupEnvelope {
  format: typeof PERSONAL_BACKUP_FORMAT
  schema_version: typeof PERSONAL_BACKUP_SCHEMA_VERSION
  backup_id: string
  created_at: string
  payload_json: string
  payload_sha256: string
}

export interface PersonalBackupAsset {
  draft_id: string
  asset_id: string
  data_base64: string
}

export interface PersonalBackupPayload {
  schema_version: typeof PERSONAL_BACKUP_SCHEMA_VERSION
  snapshots: StoredSnapshotRecord[]
  notebooks: {
    revisions: StoredNotebookRecord[]
    receipts: StoredReceiptRecord[]
  }
  inbox: {
    drafts: StoredDraftRecord[]
    assets: PersonalBackupAsset[]
    submissions: StoredSubmissionRecord[]
    outcomes: StoredInboxSubmissionOutcomeRecord[]
    receipts: StoredInboxReceiptRecord[]
    statuses: StoredInboxStatusRecord[]
    deletions: InboxDeletionRecord[]
  }
}

export interface PersonalBackupCounts {
  snapshots: number
  notebook_revisions: number
  notebook_receipts: number
  drafts: number
  assets: number
  submissions: number
  outcomes: number
  inbox_receipts: number
  statuses: number
  deletions: number
  original_image_bytes: number
}

/** Shared preflight budget; stores charge one logical row at a time before retaining it. */
export interface PersonalBackupExportBudget {
  serialized_record_bytes: number
  item_count: number
  original_image_bytes: number
}

/** Safe summary for the confirmation screen; it intentionally contains no private text. */
export interface PersonalBackupPreview {
  format: typeof PERSONAL_BACKUP_FORMAT
  schema_version: typeof PERSONAL_BACKUP_SCHEMA_VERSION
  backup_id: string
  created_at: string
  payload_sha256: string
  file_size: number
  counts: PersonalBackupCounts
  trip_count: number
}

/** A verified export artifact. Native callers pass the safe cache filename/hash to TripBackupFiles. */
export interface PersonalBackupExportResult extends PersonalBackupPreview {
  file_name: string
  /** Alias used by the native document bridge contract. */
  byte_size: number
  file_sha256: string
  browser_blob: Blob | null
}

export interface PersonalBackupImportPreview extends PersonalBackupPreview {
  target_state: 'empty' | 'identical' | 'has_pending' | 'nonempty_conflict'
}

export type PersonalBackupImportPhase = 'staged' | 'snapshots' | 'notebooks' | 'inbox' | 'verify'

/** Device-local recovery journal. Never included in exported backups. */
export interface PendingPersonalBackupImport {
  schema_version: 1
  backup_id: string
  payload_sha256: string
  file_sha256: string
  file_size: number
  staged_file_name: string
  phase: PersonalBackupImportPhase
  current_target: string | null
  snapshot_index: number
  notebook_revision_index: number
  notebook_receipt_index: number
  inbox_draft_index: number
  inbox_asset_index: number
  inbox_submission_index: number
  inbox_outcome_index: number
  inbox_receipt_index: number
  inbox_status_index: number
  inbox_deletion_index: number
  created_at: string
  updated_at: string
}

/** Short-lived authority created only after the matching pending package was durably recorded. */
export interface BackupRestorePermit {
  backup_id: string
  payload_sha256: string
  target_key: string
  isCurrent(): Promise<boolean>
}

/** Device-local receipt that proves all package records were read back after restore. */
export interface PersonalBackupImportReceipt {
  schema_version: 1
  backup_id: string
  payload_sha256: string
  restored_at: string
  status: 'restored'
}

export interface PersonalBackupServiceState {
  pending: PendingPersonalBackupImport | null
  restoring: boolean
  recovery_required?: boolean
}

export interface PersonalBackupPendingRead {
  pending: PendingPersonalBackupImport | null
  recovery_required: boolean
  /** True only when a damaged initial/tail journal is provably before any target authorization. */
  rebuild_initial_allowed: boolean
}

/** M4 private local metadata adapter; domain rows remain owned by the three existing stores. */
export interface PersonalBackupStore {
  writeExportCache(fileName: string, bytes: Uint8Array, expectedSha256: string): Promise<Uint8Array>
  readExportCache(fileName: string, expectedByteSize: number, expectedSha256: string): Promise<Uint8Array>
  cleanupExport(fileName: string): Promise<void>
  stageImport(input: { backup_id: string; payload_sha256: string; file_sha256: string; file_size: number; bytes: Uint8Array }): Promise<void>
  readStagedImport(input: { file_name: string; file_sha256: string; file_size: number }): Promise<Uint8Array>
  cleanupStagedImport(fileName: string): Promise<void>
  readPending(): Promise<PersonalBackupPendingRead>
  beginPending(pending: PendingPersonalBackupImport): Promise<PendingPersonalBackupImport>
  appendPending(pending: PendingPersonalBackupImport): Promise<PendingPersonalBackupImport>
  readReceipt(backupId: string): Promise<PersonalBackupImportReceipt | null>
  completeImport(receipt: PersonalBackupImportReceipt): Promise<void>
  createPermit(input: { backup_id: string; payload_sha256: string; target_key: string }): Promise<BackupRestorePermit>
  clearCurrentTarget(pending: PendingPersonalBackupImport): Promise<PendingPersonalBackupImport>
  cancelPending(input: { backup_id: string; payload_sha256: string }): Promise<void>
}

export interface PersonalBackupRestoreResult {
  state: 'restored' | 'pending'
  preview: PersonalBackupImportPreview
  receipt: PersonalBackupImportReceipt | null
}

/** Public UI-facing workflow. Import inspection is read-only; restore is called only after confirmation. */
export interface PersonalBackupService {
  createBackup(): Promise<PersonalBackupExportResult>
  cleanupExport(fileName: string): Promise<void>
  inspectImport(file: File): Promise<PersonalBackupImportPreview>
  restoreImport(file: File, expected: Pick<PersonalBackupImportPreview, 'backup_id' | 'payload_sha256'>): Promise<PersonalBackupRestoreResult>
  getState(): Promise<PersonalBackupServiceState>
  resumeImport(file?: File): Promise<PersonalBackupRestoreResult>
  cancelImport(): Promise<void>
}
