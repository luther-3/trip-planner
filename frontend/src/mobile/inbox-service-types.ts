import type {
  CreateImageDraftInput,
  CreateTextDraftInput,
  DraftView,
  InboxDraftScanResult,
  InboxOptions,
  SubmissionSelection
} from './inbox-types'

export type InboxServiceErrorCode =
  | 'not_connected'
  | 'operation_in_progress'
  | 'network_unavailable'
  | 'draft_not_found'
  | 'draft_read_only'
  | 'invalid_selection'
  | 'options_unavailable'
  | 'submission_unconfirmed'
  | 'context_stale'
  | 'server_mismatch'
  | 'connection_changed'
  | 'receipt_invalid'
  | 'storage_failed'

export interface InboxServicePublic {
  createTextDraft(input: CreateTextDraftInput): Promise<DraftView>
  createImageDraft(input: CreateImageDraftInput): Promise<DraftView>
  listDrafts(): Promise<InboxDraftScanResult>
  readDraft(draftId: string): Promise<DraftView>
  readDraftImage(draftId: string, assetId: string): Promise<Blob>
  deleteDraft(draftId: string): Promise<void>
  loadInboxOptions(): Promise<InboxOptions>
  submitDraft(draftId: string, selection: SubmissionSelection): Promise<DraftView>
  refreshDraftStatus(draftId: string): Promise<DraftView>
}
