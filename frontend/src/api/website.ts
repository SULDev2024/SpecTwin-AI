export type Capability = {live_enabled: boolean; credentials_configured: boolean; max_requests: number; available_models?: string[]};
export type AnalysisJob = {
  model?: string;
  official_recovery?: boolean;
  job_id: string; document_id: string; status: string; phase: string;
  completed_phases: string[]; budget: number; attempts_used: number; tokens: number | null;
  elapsed_seconds: number; error: string | null; cancel_requested: boolean; run_id: string | null;
  downstream_phases?: {name: string; status: string; seconds: number; code: string | null}[];
  parent_job_id?: string; historical_attempts?: number; historical_tokens?: number; total_attempts_used?: number;
  validation_issues?: {stage: string; kind: string; reason: string; missing?: string[]; unexpected?: string[]}[];
  recovery?: {accepted_requirements: number; accepted_assessments?: number; potential_findings?: number; target_aliases?: string[]; required_requests?: number; estimated_total_tokens?: number; reserved_total_tokens?: number; unresolved_source_ids: string[]; preserved_phases: string[]; pending_phases: string[]; quarantine_count: number; blockers?: string[]};
};
export type LocalRun = {run_id: string; document_id: string; filename: string; generated_at: string; status: string};
export const terminal = (status: string) => ['completed', 'partial', 'failed', 'cancelled', 'interrupted', 'prepared'].includes(status);
