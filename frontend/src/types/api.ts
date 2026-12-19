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

export interface ConversationSummary {
  id: string;
  title: string;
  state: InvestigationState;
  latest_id: string;
  created_at: string;
}

export interface ConversationTurn extends InvestigationDetail {
  thread_id: string;
}

export interface ClarificationExchange {
  prompt?: string | null;
  reply: string;
}

export interface EvidenceCitation {
  id: string;
  url: string;
  clause: string;
  page: number;
  excerpt: string;
}

export interface InvestigationAnswer {
  status: "answered" | "clarify" | "unsupported" | "denied" | "busy" | "provider_error" | string;
  message?: string;
  summary?: string;
  report?: string;
  rows?: Record<string, string | number | null>[];
  sql?: string;
  dates?: Record<string, string>;
  units?: string;
  evidence_ids?: string[];
  citations?: EvidenceCitation[];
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
