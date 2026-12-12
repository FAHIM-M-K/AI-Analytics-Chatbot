import type {
  AuthConfig,
  CatalogEntry,
  InvestigationDetail,
  InvestigationSummary,
} from "../types/api";
import { startSignIn } from "./auth";

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

export async function fetchAuthConfig(): Promise<AuthConfig> {
  const response = await fetch("/v1/auth/config");
  if (!response.ok) {
    throw new ApiError("Could not load authentication configuration", response.status);
  }
  return (await response.json()) as AuthConfig;
}

export async function apiFetch(
  path: string,
  accessToken: string,
  config: AuthConfig,
  options: {
    body?: unknown;
    signal?: AbortSignal;
    headers?: Record<string, string>;
    method?: string;
  } = {},
): Promise<Response> {
  const method = options.method ?? (options.body ? "POST" : "GET");
  const response = await fetch(`/v1/${path}`, {
    method,
    signal: options.signal,
    headers: {
      Authorization: `Bearer ${accessToken}`,
      ...options.headers,
      ...(options.body ? { "Content-Type": "application/json" } : {}),
    },
    body: options.body ? JSON.stringify(options.body) : undefined,
  });

  if (response.status === 401) {
    await startSignIn(config, true);
    throw new ApiError("Your sign-in expired. Reconnecting…", 401);
  }

  if (!response.ok) {
    const payload = (await response.json().catch(() => ({}))) as { detail?: unknown };
    const detail =
      typeof payload.detail === "string"
        ? payload.detail
        : `Request failed (${response.status})`;
    throw new ApiError(detail, response.status);
  }

  return response;
}

export async function fetchCatalog(
  accessToken: string,
  config: AuthConfig,
): Promise<CatalogEntry[]> {
  const res = await apiFetch("reports", accessToken, config);
  return (await res.json()) as CatalogEntry[];
}

export async function fetchHistory(
  accessToken: string,
  config: AuthConfig,
): Promise<InvestigationSummary[]> {
  const res = await apiFetch("investigations", accessToken, config);
  return (await res.json()) as InvestigationSummary[];
}

export async function fetchInvestigation(
  id: string,
  accessToken: string,
  config: AuthConfig,
  signal?: AbortSignal,
): Promise<InvestigationDetail> {
  const res = await apiFetch(`investigations/${id}`, accessToken, config, { signal });
  return (await res.json()) as InvestigationDetail;
}

export const STAGE_LABELS: Record<string, string> = {
  queued: "Waiting for a worker",
  running: "Investigation running",
  succeeded: "Investigation complete",
  awaiting_clarification: "Clarification needed",
  failed: "Investigation failed",
  expired: "Investigation expired",
  cancelled: "Investigation cancelled",
  retrieving: "Finding report definitions",
  context_retrieved: "Report definitions found",
  query_running: "Running the report",
};

export function formatStage(stage: string): string {
  return STAGE_LABELS[stage] ?? stage.replaceAll("_", " ");
}

export function groupHistoryByDate(
  entries: InvestigationSummary[],
): { label: string; items: InvestigationSummary[] }[] {
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const oneDay = 86_400_000;

  const groups: Record<string, InvestigationSummary[]> = {
    Today: [],
    Yesterday: [],
    "Last 7 Days": [],
    Older: [],
  };

  for (const entry of entries) {
    const ts = new Date(entry.created_at).getTime();
    if (ts >= startOfToday) {
      groups.Today.push(entry);
    } else if (ts >= startOfToday - oneDay) {
      groups.Yesterday.push(entry);
    } else if (ts >= startOfToday - 7 * oneDay) {
      groups["Last 7 Days"].push(entry);
    } else {
      groups.Older.push(entry);
    }
  }

  return Object.entries(groups)
    .filter(([, items]) => items.length > 0)
    .map(([label, items]) => ({ label, items }));
}

export function timeOfDayGreeting(): string {
  const hour = new Date().getHours();
  if (hour < 12) return "Good Morning";
  if (hour < 18) return "Good Afternoon";
  return "Good Evening";
}
