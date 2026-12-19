import { useEffect, useRef, useState, type ComponentProps, type FormEvent } from "react";
import { PanelLeft } from "lucide-react";
import type {
  AuthConfig,
  CatalogEntry,
  ConversationSummary,
  InvestigationDetail,
  InvestigationState,
} from "./types/api";
import {
  apiFetch,
  fetchAuthConfig,
  fetchCatalog,
  fetchConversations,
  fetchConversationTurns,
  fetchInvestigation,
  formatStage,
} from "./lib/api";
import {
  clearSessionFlags,
  completeSignIn,
  decodeJwtProfile,
  hasActiveSessionFlag,
  performSignOut,
  startSignIn,
} from "./lib/auth";
import { SignInView } from "./components/SignInView";
import { Sidebar } from "./components/Sidebar";
import { ThreadView } from "./components/ThreadView";
import { Composer } from "./components/Composer";

const TERMINAL_STATES = new Set<InvestigationState>([
  "succeeded",
  "failed",
  "cancelled",
  "expired",
  "awaiting_clarification",
]);

const THREAD_STORAGE_KEY = "finlytics-investigation";

function upsertTurn(turns: InvestigationDetail[], next: InvestigationDetail) {
  return turns.some((turn) => turn.id === next.id)
    ? turns.map((turn) => turn.id === next.id ? next : turn)
    : [...turns, next];
}

function rememberThread(threadId: string | null) {
  const url = new URL(location.href);
  if (threadId) {
    url.searchParams.set("investigation", threadId);
    sessionStorage.setItem(THREAD_STORAGE_KEY, threadId);
  } else {
    url.searchParams.delete("investigation");
    sessionStorage.removeItem(THREAD_STORAGE_KEY);
  }
  window.history.replaceState(null, "", url);
}


interface Session {
  config: AuthConfig;
  accessToken: string;
  idToken: string | null;
  reports: CatalogEntry[];
  entries: ConversationSummary[];
  initialThread: string | null;
}

function errorMessage(error: unknown, fallback: string) {
  return error instanceof Error ? error.message : fallback;
}

async function initialize(config: AuthConfig): Promise<Session | null> {
  const params = new URLSearchParams(location.search);
  const initialThread = params.get("investigation") || sessionStorage.getItem(THREAD_STORAGE_KEY);
  if (!params.has("code") && !params.has("error")) {
    if (hasActiveSessionFlag()) await startSignIn(config, true);
    clearSessionFlags();
    return null;
  }
  const tokens = await completeSignIn(config, params, initialThread);
  if (!tokens) {
    clearSessionFlags();
    return null;
  }
  const [reports, entries] = await Promise.all([
    fetchCatalog(tokens.accessToken, config), fetchConversations(tokens.accessToken, config),
  ]);
  return { config, ...tokens, reports, entries, initialThread };
}

export function App() {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [session, setSession] = useState<Session | null>(null);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const bootstrap = useRef<Promise<Session | null> | null>(null);

  useEffect(() => {
    let cancelled = false;
    bootstrap.current ??= fetchAuthConfig().then((cfg) => {
      setConfig(cfg);
      return initialize(cfg);
    });
    bootstrap.current
      .then((result) => { if (!cancelled) setSession(result); })
      .catch((error) => { if (!cancelled) setError(errorMessage(error, "Initialization failed")); })
      .finally(() => { if (!cancelled) setReady(true); });
    return () => { cancelled = true; };
  }, []);

  if (!ready) {
    return (
      <div className="flex h-full items-center justify-center bg-white text-xs text-[#697386]">
        Loading Finlytics.
      </div>
    );
  }
  if (session) return <Workspace {...session} />;
  return <SignInView error={error} onSignIn={() => {
    if (!config) return;
    setError(null);
    startSignIn(config).catch((err) => setError(errorMessage(err, "Sign-in failed")));
  }} />;
}

function Workspace({ config, accessToken, idToken, reports: catalog, entries, initialThread }: Session) {
  const user = decodeJwtProfile(idToken ?? accessToken);
  const [conversations, setConversations] = useState(entries);
  const [threadId, setThreadId] = useState<string | null>(initialThread);
  const [turns, setTurns] = useState<InvestigationDetail[]>([]);
  const activeJob = turns.at(-1);
  const activeJobId = activeJob?.id;
  const state = activeJob?.state ?? "";
  const [statusText, setStatusText] = useState("");
  const [question, setQuestion] = useState("");
  const [loading, setLoading] = useState(Boolean(initialThread));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth >= 1024);
  const stream = useRef<AbortController | null>(null);
  const pendingRef = useRef<{ correlation: string; key: string } | null>(null);

  const refreshSidebar = async (signal?: AbortSignal) => {
    const list = await fetchConversations(accessToken, config);
    if (!signal?.aborted) setConversations(list);
  };

  async function watch(job: InvestigationDetail, signal: AbortSignal) {
    let cursor = "0";
    try {
      for (;;) {
        if (signal.aborted) return;
        setTurns((prev) => upsertTurn(prev, job));
        setStatusText(job.answer ? "" : formatStage(job.state));
        if (TERMINAL_STATES.has(job.state)) {
          await refreshSidebar(signal);
          return;
        }
        const response = await apiFetch(`investigations/${job.id}/events`, accessToken, config, {
          signal, headers: { "Last-Event-ID": cursor },
        });
        if (!response.body) throw new Error("Progress stream unavailable");
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffer = "";
        try {
          while (!signal.aborted) {
            const { done, value } = await reader.read();
            if (done || signal.aborted) break;
            buffer += value;
            let end: number;
            while ((end = buffer.indexOf("\n\n")) >= 0) {
              for (const line of buffer.slice(0, end).split("\n")) {
                if (line.startsWith("id: ")) cursor = line.slice(4);
                if (line.startsWith("data: ")) setStatusText(formatStage(line.slice(6)));
              }
              buffer = buffer.slice(end + 2);
            }
          }
        } finally {
          reader.releaseLock();
        }
        if (signal.aborted) return;
        job = await fetchInvestigation(job.id, accessToken, config, signal);
      }
    } catch (err) {
      if (!signal.aborted) {
        setError(errorMessage(err, "Connection interrupted"));
        setStatusText("Select the conversation again to reconnect.");
      }
    }
  }

  async function openThread(id: string | null, navigate = true) {
    stream.current?.abort();
    const controller = new AbortController();
    stream.current = controller;
    setThreadId(id);
    if (navigate) setSidebarOpen(window.innerWidth >= 1024);
    rememberThread(id);
    setQuestion("");
    setError(null);
    setStatusText("");
    if (navigate || !id) setTurns([]);
    setLoading(Boolean(id));
    if (!id) return;
    try {
      const list = await fetchConversationTurns(id, accessToken, config, controller.signal);
      if (controller.signal.aborted) return;
      setTurns(list);
      const latest = list.at(-1);
      if (latest && !TERMINAL_STATES.has(latest.state)) void watch(latest, controller.signal);
      else if (latest && !latest.answer) setStatusText(formatStage(latest.state));
    } catch (err) {
      if (!controller.signal.aborted) setError(errorMessage(err, "Failed to load conversation"));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    void openThread(initialThread, false);
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && window.innerWidth < 1024) setSidebarOpen(false);
    };
    window.addEventListener("keydown", escape);
    return () => {
      stream.current?.abort();
      window.removeEventListener("keydown", escape);
    };
    // Authentication and the initial thread are fixed for this mount.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function mutate(operation: () => Promise<void>, fallback: string) {
    if (busy || loading) return;
    setError(null);
    setBusy(true);
    try {
      await operation();
      await refreshSidebar();
    } catch (err) {
      setError(errorMessage(err, fallback));
    } finally {
      setBusy(false);
    }
  }

  async function submit(body: { question: string; thread_id?: string; parent_id?: string; refresh_cutoff?: string }) {
    const correlation = JSON.stringify(body);
    if (pendingRef.current?.correlation !== correlation) {
      pendingRef.current = { correlation, key: crypto.randomUUID() };
    }
    const response = await apiFetch("investigations", accessToken, config, {
      body, headers: { "Idempotency-Key": pendingRef.current.key },
    });
    const created = await response.json() as { id: string; thread_id: string };
    pendingRef.current = null;
    await openThread(created.thread_id, false);
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    const trimmed = question.trim();
    if (trimmed.length < 3 || (state && !TERMINAL_STATES.has(state))) return;
    await mutate(async () => {
      if (state === "awaiting_clarification" && activeJob && threadId) {
        await apiFetch(`investigations/${activeJob.id}/clarify`, accessToken, config, {
          body: { question: trimmed, prompt_version: activeJob.prompt_version },
        });
        await openThread(threadId, false);
        return;
      }
      const parent = state === "succeeded" ? activeJob :
        [...turns].reverse().find((turn) => turn.state === "succeeded" && turn.answer?.status === "answered");
      await submit({
        question: trimmed,
        ...(threadId ? { thread_id: threadId } : {}),
        ...(parent ? { parent_id: parent.id } : {}),
      });
    }, "Submission failed");
  }

  function handleRefreshCutoff(cutoffIso: string) {
    if (!activeJobId || !threadId) return;
    void mutate(() => submit({
      question: "Refresh with cutoff " + cutoffIso,
      thread_id: threadId, parent_id: activeJobId, refresh_cutoff: cutoffIso,
    }), "Refresh failed");
  }

  function handleCancel() {
    if (!activeJobId || !threadId) return;
    void mutate(async () => {
      await apiFetch(`investigations/${activeJobId}/cancel`, accessToken, config, { method: "POST" });
      await openThread(threadId, false);
    }, "Cancel failed");
  }

  const selectedSummary = conversations.find((item) => item.id === threadId);

  const composerProps = {
    question, state, busy: busy || loading, error,
    onQuestionChange: setQuestion, onSubmit: handleSubmit, onCancel: handleCancel,
  } satisfies Omit<ComponentProps<typeof Composer>, "variant">;

  return (
    <div className="flex h-full overflow-hidden bg-white text-[#0a2540]">
      <Sidebar
        open={sidebarOpen}
        onToggle={() => setSidebarOpen((open) => !open)}
        entries={conversations}
        selectedId={threadId}
        busy={busy || loading}
        user={user}
        onSelect={(id) => void openThread(id)}
        onNewInvestigation={() => {
          pendingRef.current = null;
          void openThread(null);
        }}
        onSignOut={() => performSignOut(config, idToken)}
      />

      <div className="sunrise-canvas flex min-w-0 flex-1 flex-col">
        <header
          className={`relative z-10 flex h-12 shrink-0 items-center px-4 sm:px-6 ${
            sidebarOpen ? "lg:hidden" : ""
          }`}
        >
          <button
            type="button"
            onClick={() => setSidebarOpen((open) => !open)}
            aria-label={sidebarOpen ? "Hide sidebar" : "Show sidebar"}
            aria-expanded={sidebarOpen}
            title={sidebarOpen ? "Hide sidebar" : "Show sidebar"}
            className="rounded-lg p-1.5 text-[#697386] transition hover:bg-[#e3e8ee]/60 hover:text-[#0a2540]"
          >
            <PanelLeft className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        {!threadId ? (
          <main className="thin-scroll flex flex-1 flex-col overflow-y-auto">
            <Composer
              variant="welcome"
              catalog={catalog}
              {...composerProps}
            />
          </main>
        ) : (
          <>
            <main aria-label="Conversation" className="thin-scroll flex-1 overflow-y-auto">
              <ThreadView
                onReadCitation={async (url) => {
                  if (!url.startsWith("/v1/policies/")) throw new Error("Evidence unavailable");
                  const response = await apiFetch(url.slice(4), accessToken, config);
                  return await response.json();
                }}
                turns={turns}
                createdAt={selectedSummary?.created_at}
                statusText={statusText}
                onRefreshCutoff={handleRefreshCutoff}
              />
            </main>
            <Composer
              variant="dock"
              {...composerProps}
            />
          </>
        )}
      </div>
    </div>
  );
}
