import { useEffect, useRef, type FormEvent, type KeyboardEvent } from "react";
import { ArrowUp, ChevronRight, Square } from "lucide-react";
import type { CatalogEntry, InvestigationState } from "../types/api";

const EXAMPLES: Record<string, { label: string; prompt: string }> = {
  posted_spend: {
    label: "November hosting spend by vendor",
    prompt: "Show November 2026 hosting costs by vendor for Engineering.",
  },
  earned_revenue: {
    label: "November revenue by product",
    prompt: "Show earned revenue by product for November 2026.",
  },
  bookings: {
    label: "October bookings by customer",
    prompt: "Show October 2026 signed bookings by customer.",
  },
};

interface ComposerProps {
  variant: "welcome" | "dock";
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

  const [label, actionLabel, placeholder] = clarification
    ? ["Your clarification", "Send clarification", "Reply to Finlytics."]
    : isFollowUp
      ? ["Follow-up question", "Run follow-up", "Ask a follow-up."]
      : ["Your question", "Run investigation", variant === "welcome"
          ? "Ask a question about your department's data." : "Ask a question."];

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
      className="stripe-card relative z-10 flex items-end gap-2.5 rounded-2xl bg-white py-2.5 pr-2.5 pl-4 transition focus-within:ring-2 focus-within:ring-[#2b96c0]/40"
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
        className="my-1 w-full resize-none bg-transparent text-sm leading-relaxed text-[#0a2540] placeholder:text-[#8792a2] focus:outline-none disabled:opacity-50"
      />

      <div className="flex shrink-0 items-center gap-2">
        {showCancel && (
          <button
            type="button"
            disabled={busy}
            onClick={onCancel}
            className="inline-flex h-8 items-center gap-1.5 rounded-full border border-[#e3e8ee] bg-white px-3 text-xs font-medium text-[#425466] transition hover:border-red-200 hover:bg-red-50 hover:text-red-700 disabled:opacity-50"
          >
            <Square className="h-3 w-3 fill-current" aria-hidden="true" />
            Cancel investigation
          </button>
        )}

        <button
          type="submit"
          disabled={busy || running}
          aria-label={actionLabel}
          title={actionLabel}
          className="inline-flex h-9 w-9 items-center justify-center rounded-xl bg-[#08679f] text-white shadow-xs transition hover:bg-[#043f77] disabled:opacity-40"
        >
          <ArrowUp className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </form>
  );

  if (variant === "dock") {
    return (
      <div className="relative z-10 shrink-0 px-4 pt-2 pb-4 sm:px-6">
        <div className="mx-auto max-w-2xl">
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
      <div className="w-full max-w-lg">
        <div className="text-center">
          <h1 className="text-3xl font-semibold tracking-[-0.03em] text-[#0a2540] sm:text-4xl">
            What would you like to analyze?
          </h1>
          <p className="mt-2.5 text-sm text-[#425466]">
            Ask about vendor spend, earned revenue, or signed deals.
          </p>
        </div>

        {error && (
          <p role="alert" className="mt-5 rounded-xl border border-red-200 bg-red-50 px-4 py-2.5 text-sm text-red-700">
            {error}
          </p>
        )}

        <div className="mt-8">{formCard}</div>

        {examples.length > 0 && (
          <div className="mt-6 space-y-2">
            <p className="text-[11px] font-medium text-[#697386]">Examples of queries:</p>
            <div className="flex flex-col items-start gap-1.5">
              {examples.map((example) => (
                <button
                  key={example.id}
                  type="button"
                  onClick={() => {
                    onQuestionChange(example.prompt);
                    inputRef.current?.focus();
                  }}
                  className="inline-flex items-center gap-1.5 rounded-full border border-[#e3e8ee] bg-white/90 px-3.5 py-1.5 text-left text-xs text-[#425466] shadow-2xs transition hover:-translate-y-px hover:border-[#2b96c0]/50 hover:bg-white hover:text-[#0a2540]"
                >
                  <span>{example.label}</span>
                  <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[#8792a2]" aria-hidden="true" />
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
