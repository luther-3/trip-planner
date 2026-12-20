import type { SnapshotPayload } from './snapshot-types'

export type NotebookEntryKind = 'note' | 'todo'

export type NotebookAnchor =
  | { kind: 'trip'; target_id: string; label: string }
  | { kind: 'readiness'; target_id: string; label: string }

export interface NotebookEntry {
  id: string
  kind: NotebookEntryKind
  text: string
  completed: boolean
  deleted: boolean
  revision: number
  created_at: string
  updated_at: string
  source_trip_version_id: string
  source_plan_hash: string
  anchor: NotebookAnchor
}

export interface Notebook {
  schema_version: 1
  notebook_id: string
  server_id: string
  trip_id: string
  revision: number
  updated_at: string
  entries: NotebookEntry[]
}

export interface NotebookWire {
  schema_version: 1
  payload_json: string
  payload_sha256: string
}

export interface StoredNotebookRecord {
  storage_schema_version: 1
  saved_at: string
  wire: NotebookWire
}

export interface Receipt {
  schema_version: 1
  receipt_id: string
  server_id: string
  trip_id: string
  notebook_id: string
  revision: number
  payload_sha256: string
  received_at: string
  status: 'stored'
}

export interface StoredReceiptRecord {
  storage_schema_version: 1
  receipt: Receipt
}

/** UI-safe status; the backup flag is derived from persisted bytes and receipt, not UI JSON. */
export interface NotebookReadResult {
  notebook: Notebook | null
  receipt: Receipt | null
  read_only: boolean
  warning: string | null
  is_current_revision_backed_up: boolean
}

export interface SaveNotebookEntryInput {
  expected_notebook_revision: number
  expected_entry_revision?: number
  id?: string
  kind: NotebookEntryKind
  text: string
  completed?: boolean
  anchor: NotebookAnchor
}

/** Public UI service surface. Methods always return the freshly derived local state. */
export interface NotebookServiceApi {
  readNotebook(snapshot: SnapshotPayload): Promise<NotebookReadResult>
  saveEntry(snapshot: SnapshotPayload, input: SaveNotebookEntryInput): Promise<NotebookReadResult>
  setEntryCompleted(snapshot: SnapshotPayload, id: string, completed: boolean, expected_revision: number): Promise<NotebookReadResult>
  deleteEntry(snapshot: SnapshotPayload, id: string, expected_revision: number): Promise<NotebookReadResult>
  backupNotebook(snapshot: SnapshotPayload): Promise<NotebookReadResult>
}
