import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { PanelLeft } from "lucide-react";
import type {
  AuthConfig,
  CatalogEntry,
  InvestigationState,
  InvestigationSummary,
  ThreadTurn,
  UserProfile,
} from "./types/api";
import {
  apiFetch,
  fetchAuthConfig,
  fetchCatalog,
  fetchHistory,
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

const INVESTIGATION_STORAGE_KEY = "finlytics-investigation";

export function App() {
  const [authReady, setAuthReady] = useState(false);
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [accessToken, setAccessToken] = useState<string | null>(null);
  const [idToken, setIdToken] = useState<string | null>(null);
  const [user, setUser] = useState<UserProfile>({
    name: "Finlytics User",
    username: "employee",
    initials: "FU",
  });

  const [catalog, setCatalog] = useState<CatalogEntry[]>([]);
  const [history, setHistory] = useState<InvestigationSummary[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [threadTitle, setThreadTitle] = useState("New Chat");
  const [state, setState] = useState<InvestigationState | "">("");
  const [statusText, setStatusText] = useState("");
  const [earlierTurns, setEarlierTurns] = useState<ThreadTurn[]>([]);
  const [currentTurn, setCurrentTurn] = useState<ThreadTurn | null>(null);

  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth >= 1024);

  const streamAbortRef = useRef<AbortController | null>(null);
  const promptVersion = useRef<number | null>(null);
  const pendingRefresh = useRef<{ correlation: string; key: string } | null>(null);
  const pendingRef = useRef<{ correlation: string; key: string } | null>(null);

  const refreshHistoryList = useCallback(async (token: string, cfg: AuthConfig) => {
    const entries = await fetchHistory(token, cfg);
    setHistory(entries);
    return entries;
  }, []);

  const loadEarlierChain = useCallback(
    async (parentId: string, token: string, cfg: AuthConfig, signal: AbortSignal) => {
      const chain: ThreadTurn[] = [];
      let cursor: string | null = parentId;
      while (cursor && chain.length < 12) {
        try {
          const detail = await fetchInvestigation(cursor, token, cfg, signal);
          chain.push({
            id: detail.id,
            question: detail.question,
            clarifications: detail.clarifications,
            answer: detail.answer,
            state: detail.state,
          });
          cursor = detail.parent_id;
        } catch (err) {
          if (signal.aborted) return;
          const status = (err as { status?: number }).status;
          if (status === 403 || status === 404) break;
          throw err;
        }
      }
      if (!signal.aborted) {
        setEarlierTurns(chain.reverse());
      }
    },
    [],
  );

  const watchInvestigation = useCallback(
    async (id: string, token: string, cfg: AuthConfig, signal: AbortSignal) => {
      let lastEvent = "0";
      let earlierLoaded = false;

      for (;;) {
        const job = await fetchInvestigation(id, token, cfg, signal);
        if (signal.aborted) return;

        promptVersion.current = job.prompt_version;
        setState(job.state);
        if (job.question) setThreadTitle(job.question);
        setCurrentTurn({
          id: job.id,
          question: job.question,
          clarifications: job.clarifications ?? [],
          answer: job.answer,
          state: job.state,
        });
        setStatusText(job.answer ? "" : formatStage(job.state));

        if (!earlierLoaded && job.parent_id) {
          earlierLoaded = true;
          loadEarlierChain(job.parent_id, token, cfg, signal).catch((err) => {
            if (!signal.aborted) {
              setError(err instanceof Error ? err.message : "Failed to load earlier turns");
            }
          });
        }

        if (TERMINAL_STATES.has(job.state)) {
          await refreshHistoryList(token, cfg);
          return;
        }

        const response = await apiFetch(`investigations/${id}/events`, token, cfg, {
          signal,
          headers: { "Last-Event-ID": lastEvent },
        });
        if (!response.body) return;

        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffer = "";
        for (;;) {
          const { done, value } = await reader.read();
          if (done || signal.aborted) break;
          buffer += value;
          let end: number;
          while ((end = buffer.indexOf("\n\n")) >= 0) {
            const lines = buffer.slice(0, end).split("\n");
            buffer = buffer.slice(end + 2);
            const cursor = lines.find((line) => line.startsWith("id: "));
            const data = lines.find((line) => line.startsWith("data: "));
            if (cursor) lastEvent = cursor.slice(4);
            if (data) setStatusText(formatStage(data.slice(6)));
          }
        }
      }
    },
    [loadEarlierChain, refreshHistoryList],
  );

  const selectInvestigation = useCallback(
    (
      id: string | null,
      initialQuestion = "",
      initialState: InvestigationState | "" = id ? "running" : "",
      tokenOverride?: string,
      cfgOverride?: AuthConfig,
    ) => {
      streamAbortRef.current?.abort();
      const controller = new AbortController();
      streamAbortRef.current = controller;

      promptVersion.current = null;
      setSelectedId(id);
      setState(initialState);
      setSidebarOpen(window.innerWidth >= 1024);
      setError(null);
      setQuestion("");
      setEarlierTurns([]);

      if (id) {
        setThreadTitle(initialQuestion || "Investigation");
        setCurrentTurn({
          id,
          question: initialQuestion,
          clarifications: [],
          answer: null,
          state: (initialState || "running") as InvestigationState,
        });
        setStatusText(initialState ? formatStage(initialState) : "");
      } else {
        setThreadTitle("New Chat");
        setCurrentTurn(null);
        setStatusText("");
      }

      const url = new URL(location.href);
      if (id) {
        url.searchParams.set("investigation", id);
        sessionStorage.setItem(INVESTIGATION_STORAGE_KEY, id);
      } else {
        url.searchParams.delete("investigation");
        sessionStorage.removeItem(INVESTIGATION_STORAGE_KEY);
      }
      window.history.replaceState(null, "", url);

      const token = tokenOverride ?? accessToken;
      const cfg = cfgOverride ?? config;
      if (id && token && cfg) {
        watchInvestigation(id, token, cfg, controller.signal).catch((err) => {
          if (!controller.signal.aborted) {
            setError(err instanceof Error ? err.message : "Connection interrupted");
            setStatusText("Select the investigation again to reconnect.");
          }
        });
      }
    },
    [accessToken, config, watchInvestigation],
  );

  useEffect(() => {
    let cancelled = false;
    async function bootstrap() {
      const params = new URLSearchParams(location.search);
      const initialId =
        params.get("investigation") || sessionStorage.getItem(INVESTIGATION_STORAGE_KEY);
      try {
        const cfg = await fetchAuthConfig();
        if (cancelled) return;
        setConfig(cfg);

        let token: string | null = null;
        let idTok: string | null = null;

        if (params.has("code") || params.has("error")) {
          const result = await completeSignIn(cfg, params, initialId);
          if (result) {
            token = result.accessToken;
            idTok = result.idToken;
          }
        } else if (hasActiveSessionFlag()) {
          await startSignIn(cfg, true);
          return;
        }

        if (!token) {
          clearSessionFlags();
          setAuthReady(true);
          return;
        }

        if (cancelled) return;
        setAccessToken(token);
        setIdToken(idTok);
        setUser(decodeJwtProfile(idTok ?? token));

        const [reports, entries] = await Promise.all([
          fetchCatalog(token, cfg),
          fetchHistory(token, cfg),
        ]);
        if (cancelled) return;
        setCatalog(reports);
        setHistory(entries);
        setAuthReady(true);

        if (initialId) {
          const match = entries.find((e) => e.id === initialId);
          selectInvestigation(initialId, match?.question ?? "", "running", token, cfg);
        }
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Initialization failed");
          setAuthReady(true);
        }
      }
    }

    bootstrap();
    return () => {
      cancelled = true;
      streamAbortRef.current?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const onEscape = (e: KeyboardEvent) => {
      if (e.key === "Escape" && sidebarOpen && window.innerWidth < 1024) {
        setSidebarOpen(false);
      }
    };
    window.addEventListener("keydown", onEscape);
    return () => window.removeEventListener("keydown", onEscape);
  }, [sidebarOpen]);

  const handleSignIn = () => {
    if (!config) return;
    setError(null);
    startSignIn(config).catch((err) => {
      setError(err instanceof Error ? err.message : "Sign-in failed");
    });
  };

  const handleSignOut = () => {
    streamAbortRef.current?.abort();
    if (config) performSignOut(config, idToken);
  };

  const createInvestigation = async (
    body: { question: string; parent_id?: string; refresh_cutoff?: string },
    token: string,
    cfg: AuthConfig,
  ) => {
    const pending = body.refresh_cutoff ? pendingRefresh : pendingRef;
    const correlation = JSON.stringify(body);
    if (pending.current?.correlation !== correlation) {
      pending.current = { correlation, key: crypto.randomUUID() };
    }
    const attempt = pending.current;
    const response = await apiFetch("investigations", token, cfg, {
      body,
      headers: { "Idempotency-Key": attempt.key },
    });
    const created = (await response.json()) as { id: string };
    if (pending.current === attempt) pending.current = null;
    return created.id;
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (busy || !accessToken || !config) return;
    const trimmed = question.trim();
    if (trimmed.length < 3) return;

    setError(null);
    const isClarification = state === "awaiting_clarification";
    const body = {
      question: trimmed,
      ...(state === "succeeded" && selectedId ? { parent_id: selectedId } : {}),
    };
    setBusy(true);
    try {
      if (isClarification && selectedId) {
        if (promptVersion.current === null) return;
        await apiFetch(`investigations/${selectedId}/clarify`, accessToken, config, {
          body: { question: trimmed, prompt_version: promptVersion.current },
        });
        selectInvestigation(selectedId, threadTitle, "queued");
      } else {
        const id = await createInvestigation(body, accessToken, config);
        selectInvestigation(id, trimmed, "queued");
      }
      await refreshHistoryList(accessToken, config);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Submission failed");
    } finally {
      setBusy(false);
    }
  };

  const handleRefreshCutoff = async (cutoffIso: string) => {
    if (busy || !accessToken || !config || !selectedId) return;
    setError(null);
    setBusy(true);
    try {
      const prompt = `Refresh with cutoff ${cutoffIso}`;
      const body = { question: prompt, parent_id: selectedId, refresh_cutoff: cutoffIso };
      const id = await createInvestigation(body, accessToken, config);
      selectInvestigation(id, prompt, "queued");
      await refreshHistoryList(accessToken, config);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Refresh failed");
    } finally {
      setBusy(false);
    }
  };

  const handleCancel = async () => {
    if (!accessToken || !config || !selectedId) return;
    try {
      await apiFetch(`investigations/${selectedId}/cancel`, accessToken, config, {
        method: "POST",
      });
      selectInvestigation(selectedId, threadTitle, "cancelled");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Cancel failed");
    }
  };

  if (!authReady) {
    return (
      <div className="flex h-full items-center justify-center bg-white text-xs text-zinc-400">
        Loading Finlytics…
      </div>
    );
  }

  if (!accessToken) {
    return <SignInView error={error} onSignIn={handleSignIn} />;
  }

  const turns: ThreadTurn[] = [...earlierTurns, ...(currentTurn ? [currentTurn] : [])];
  const selectedSummary = history.find((item) => item.id === selectedId);

  return (
    <div className="flex h-full overflow-hidden bg-white text-[#0d0c08]">
      <Sidebar
        open={sidebarOpen}
        onToggle={() => setSidebarOpen((open) => !open)}
        entries={history}
        selectedId={selectedId}
        busy={busy}
        user={user}
        onSelect={(id, q) => selectInvestigation(id, q)}
        onNewInvestigation={() => {
          pendingRef.current = null;
          pendingRefresh.current = null;
          selectInvestigation(null);
        }}
        onSignOut={handleSignOut}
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
            className="rounded-lg p-1.5 text-zinc-500 transition hover:bg-zinc-100 hover:text-zinc-900"
          >
            <PanelLeft className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        {!selectedId ? (
          <main className="thin-scroll flex flex-1 flex-col overflow-y-auto">
            <Composer
              variant="welcome"
              catalog={catalog}
              model={config?.model}
              question={question}
              state={state}
              busy={busy}
              error={error}
              onQuestionChange={setQuestion}
              onSubmit={handleSubmit}
              onCancel={handleCancel}
            />
          </main>
        ) : (
          <>
            <main aria-label="Conversation" className="thin-scroll flex-1 overflow-y-auto">
              <ThreadView
                turns={turns}
                createdAt={selectedSummary?.created_at}
                statusText={statusText}
                onRefreshCutoff={handleRefreshCutoff}
              />
            </main>
            <Composer
              variant="dock"
              model={config?.model}
              question={question}
              state={state}
              busy={busy}
              error={error}
              onQuestionChange={setQuestion}
              onSubmit={handleSubmit}
              onCancel={handleCancel}
            />
          </>
        )}
      </div>
    </div>
  );
}
