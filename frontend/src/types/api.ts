export interface AuthConfig {
  issuer: string;
  client_id: string;
  model?: string;
}

export interface UserProfile {
  name: string;
  username: string;
  email?: string;
  initials: string;
}

export interface CatalogEntry {
  report_id: string;
  title: string;
}

export type InvestigationState =
  | "queued"
  | "running"
  | "succeeded"
  | "awaiting_clarification"
  | "failed"
  | "expired"
  | "cancelled";

export interface InvestigationSummary {
  id: string;
  question: string;
  state: InvestigationState;
  created_at: string;
}

export interface ClarificationExchange {
  prompt?: string | null;
  reply: string;
}

export interface InvestigationAnswer {
  status: "answered" | "clarify" | "unsupported" | "denied" | "busy" | "provider_error" | string;
  message?: string;
  summary?: string;
  report?: string;
  rows?: Record<string, string | number | null>[];
  sql?: string;
  parameters?: unknown[];
  dates?: Record<string, string>;
  cohort?: string[];
  metric_version?: number;
  dataset?: string;
  units?: string;
  evidence_ids?: string[];
  catalog_revision?: string;
  prompt_version?: string;
}

export interface InvestigationDetail {
  id: string;
  created_at: string;
  state: InvestigationState;
  answer: InvestigationAnswer | null;
  question: string;
  parent_id: string | null;
  prompt_version: number;
  clarifications: ClarificationExchange[];
}

export interface ThreadTurn {
  id: string;
  createdAt?: string;
  question: string;
  clarifications: ClarificationExchange[];
  answer: InvestigationAnswer | null;
  state: InvestigationState;
}
