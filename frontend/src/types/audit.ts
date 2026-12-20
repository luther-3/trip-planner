export type AuditStatus = 'queued' | 'running' | 'completed' | 'partial' | 'failed' | 'cancelled'
export interface AuditRun { id: string; trip_id: string; trip_version_id: string; trip_version_no: number; status: AuditStatus; summary?: Record<string, number> | null; created_at: string; finished_at?: string | null }
export interface AuditFinding { id: string; rule_code: string; target_kind: string; target_pointer: string; target_label: string; status: string; severity: string; message: string; details_json?: string }
export interface AuditDetail extends AuditRun { findings: AuditFinding[]; evidence: unknown[]; suggestions: unknown[]; booking_readiness: unknown[] }
