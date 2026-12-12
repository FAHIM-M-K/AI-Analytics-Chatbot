import { useEffect, useRef, type FormEvent, type KeyboardEvent } from "react";
import { ArrowUp, ChevronRight, Square } from "lucide-react";
import type { CatalogEntry, InvestigationState } from "../types/api";

const EXAMPLES: Record<string, { label: string; prompt: string }> = {
  overages: {
    label: "Compare billed vs. collected overages by account for October 2026",
    prompt:
      "Show billed and collected overage cents by account. Use October 2026 through November 9 inclusive UTC.",
  },
  recovery: {
    label: "Check October invoice recovery and remaining balances",
    prompt:
      "Show the recovery report with invoice_id, original_cents, recovered_cents, remaining_cents, and latest_outcome. Use October 2026 through November 9 inclusive UTC.",
  },
  activation: {
    label: "Measure October sandbox-to-production activation by plan",
    prompt:
      "Show the activation report with plan_name, eligible, and activated. Use October 2026 through November 9 inclusive UTC.",
  },
};

interface ComposerProps {
  variant: "welcome" | "dock";
  model?: string;
  catalog?: CatalogEntry[];
  question: string;
  state: InvestigationState | "";
  busy: boolean;
  error: string | null;
  onQuestionChange: (value: string) => void;
  onSubmit: (e: FormEvent) => void;
  onCancel: () => void;
}

export function Composer({
  variant,
  model,
  catalog = [],
  question,
  state,
  busy,
  error,
  onQuestionChange,
  onSubmit,
  onCancel,
}: ComposerProps) {
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const maxH = variant === "welcome" ? 180 : 140;

  useEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, maxH)}px`;
    el.style.overflowY = el.scrollHeight > maxH ? "auto" : "hidden";
  }, [question, maxH]);

  const running = state === "queued" || state === "running";
  const clarification = state === "awaiting_clarification";
  const isFollowUp = variant === "dock" && state === "succeeded";
  const showCancel = variant === "dock" && (running || clarification);

  const label = clarification
    ? "Your clarification"
    : isFollowUp
      ? "Follow-up question"
      : "Your question";

  const actionLabel = clarification
    ? "Send clarification"
    : isFollowUp
      ? "Run follow-up"
      : "Run investigation";

  const placeholder = clarification
    ? "Reply to Finlytics…"
    : isFollowUp
      ? "Ask a follow-up…"
      : variant === "welcome"
        ? "Ask a question about your department's data…"
        : "Ask a question…";

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (!busy && !running && question.trim().length >= 3) {
        e.currentTarget.form?.requestSubmit();
      }
    }
  };

  const formCard = (
    <form
      onSubmit={onSubmit}
      className="relative z-10 rounded-2xl border border-zinc-200/90 bg-white px-4 pt-3 pb-2.5 shadow-[0_16px_42px_-14px_rgba(4,63,119,0.14)] transition focus-within:border-[#2b96c0]/60"
    >
      <label htmlFor="question" className="sr-only">
        {label}
      </label>
      <textarea
        ref={inputRef}
        id="question"
        rows={1}
        minLength={3}
        maxLength={1000}
        required
        disabled={busy || running}
        value={question}
        onChange={(e) => onQuestionChange(e.target.value)}
        onKeyDown={handleKeyDown}
        placeholder={placeholder}
        className="w-full resize-none bg-transparent text-sm leading-relaxed text-[#0d0c08] placeholder:text-zinc-400 focus:outline-none disabled:opacity-50"
      />

      <div className="mt-2 flex items-center justify-end gap-2.5">
        {showCancel && (
          <button
            type="button"
            disabled={busy}
            onClick={onCancel}
            className="mr-auto inline-flex items-center gap-1.5 rounded-full border border-zinc-200 bg-white px-3 py-1.5 text-xs font-medium text-zinc-600 transition hover:border-red-200 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
          >
            <Square className="h-3 w-3 fill-current" aria-hidden="true" />
            Cancel investigation
          </button>
        )}

        {model && (
          <span className="inline-flex items-center rounded-lg bg-[#f0c988] px-2.5 py-1 font-mono text-[11px] font-medium text-[#0d0c08] select-none">
            {model}
          </span>
        )}

        <button
          type="submit"
          disabled={busy || running}
          aria-label={actionLabel}
          title={actionLabel}
          className="inline-flex h-8 w-8 items-center justify-center rounded-full bg-[#08679f] text-white shadow-xs transition hover:bg-[#043f77] disabled:opacity-40"
        >
          <ArrowUp className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </form>
  );

  if (variant === "dock") {
    return (
      <div className="relative z-10 shrink-0 px-4 pt-2 pb-4 sm:px-6">
        <div className="mx-auto max-w-3xl">
          {error && (
            <p role="alert" className="mb-2.5 rounded-xl border border-red-200 bg-red-50 px-3.5 py-2 text-xs text-red-700">
              {error}
            </p>
          )}
          {formCard}
        </div>
      </div>
    );
  }

  const examples = catalog
    .filter((entry) => Object.hasOwn(EXAMPLES, entry.report_id))
    .map((entry) => ({ id: entry.report_id, ...EXAMPLES[entry.report_id] }));

  return (
    <div className="relative z-10 flex flex-1 flex-col items-center justify-center px-4 py-12 sm:px-6">
      <div className="w-full max-w-xl">
        <div className="text-center">
          <h1 className="text-2xl font-semibold tracking-tight text-[#0d0c08] sm:text-3xl">
            What would you like to analyze?
          </h1>
          <p className="mt-2 text-sm text-zinc-500">
            Query authorized revenue, overages, activation, and recovery cohorts in plain English.
          </p>
        </div>

        {error && (
          <p role="alert" className="mt-5 rounded-xl border border-red-200 bg-red-50 px-4 py-2.5 text-sm text-red-700">
            {error}
          </p>
        )}

        <div className="mt-7">{formCard}</div>

        {examples.length > 0 && (
          <div className="mt-6 space-y-2">
            <p className="text-[11px] font-medium text-zinc-500">Examples of queries:</p>
            <div className="flex flex-col items-start gap-1.5">
              {examples.map((example) => (
                <button
                  key={example.id}
                  type="button"
                  onClick={() => {
                    onQuestionChange(example.prompt);
                    inputRef.current?.focus();
                  }}
                  className="inline-flex items-center gap-1.5 rounded-full border border-dashed border-zinc-300/90 bg-white/95 px-3.5 py-1.5 text-left text-xs text-zinc-700 transition hover:border-[#2b96c0]/60 hover:bg-white hover:text-[#0d0c08]"
                >
                  <span>{example.label}</span>
                  <ChevronRight className="h-3.5 w-3.5 shrink-0 text-zinc-400" aria-hidden="true" />
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
