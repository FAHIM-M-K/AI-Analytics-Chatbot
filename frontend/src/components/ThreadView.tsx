import { useEffect, useRef } from "react";
import { Loader2 } from "lucide-react";
import type { EvidenceCitation, InvestigationDetail } from "../types/api";
import { ResultCard } from "./ResultCard";

interface ThreadViewProps {
  turns: InvestigationDetail[];
  createdAt?: string;
  statusText: string;
  onRefreshCutoff: (cutoffIso: string) => void;
  onReadCitation: (url: string) => Promise<EvidenceCitation>;
}

function formatDateLabel(createdAt?: string): string {
  if (!createdAt) return "Today";
  const date = new Date(createdAt);
  if (Number.isNaN(date.getTime())) return "Today";
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const ts = date.getTime();
  if (ts >= startOfToday) return "Today";
  if (ts >= startOfToday - 86_400_000) return "Yesterday";
  return date.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

function UserBubble({ text }: { text: string }) {
  return (
    <article aria-label="You" className="flex flex-col items-end">
      <div className="max-w-[85%] rounded-2xl rounded-tr-sm border border-[#e3e8ee] bg-[#f7fafc] px-4 py-2.5 text-sm leading-relaxed text-[#0a2540] sm:max-w-[75%]">
        <p className="whitespace-pre-wrap">{text}</p>
      </div>
    </article>
  );
}

function AssistantBlock({ children }: { children: React.ReactNode }) {
  return (
    <article aria-label="Finlytics reply" className="space-y-2">
      <p className="text-xs font-semibold text-[#0a2540]">Finlytics</p>
      <div className="min-w-0 space-y-2">{children}</div>
    </article>
  );
}

export function ThreadView({
  turns,
  createdAt,
  statusText,
  onRefreshCutoff,
  onReadCitation,
}: ThreadViewProps) {
  const bottomRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [turns, statusText]);

  const lastIndex = turns.length - 1;
  const dateLabel = formatDateLabel(createdAt);

  return (
    <div className="relative z-10 mx-auto w-full max-w-3xl space-y-6 px-4 pt-6 pb-8 sm:px-6">
      <div className="flex items-center justify-center">
        <span className="rounded-full border border-[#e3e8ee] bg-[#f7fafc] px-3 py-0.5 text-[10px] font-semibold uppercase tracking-widest text-[#697386]">
          {dateLabel}
        </span>
      </div>

      {turns.map((turn, index) => {
        const isLatest = index === lastIndex;
        const active = turn.state === "queued" || turn.state === "running";
        const canRefresh =
          isLatest &&
          turn.state === "succeeded" &&
          Boolean(turn.answer?.dates);

        return (
          <div key={turn.id} className="space-y-5">
            {turn.question && <UserBubble text={turn.question} />}

            {turn.clarifications.map((exchange, cIdx) => (
              <div key={cIdx} className="space-y-4">
                {exchange.prompt && (
                  <AssistantBlock>
                    <p className="text-sm leading-relaxed text-[#425466]">
                      {exchange.prompt}
                    </p>
                  </AssistantBlock>
                )}
                {exchange.reply && <UserBubble text={exchange.reply} />}
              </div>
            ))}

            {(turn.answer || (isLatest && statusText)) && (
              <AssistantBlock>
                {isLatest && statusText && !turn.answer && (
                  <p
                    role="status"
                    className="inline-flex items-center gap-2 rounded-xl border border-[#e3e8ee] bg-white px-3 py-2 text-xs font-medium text-[#425466] shadow-2xs"
                  >
                    {active && (
                      <Loader2 className="h-3.5 w-3.5 animate-spin text-[#08679f]" aria-hidden="true" />
                    )}
                    <span>{statusText}</span>
                  </p>
                )}
                {turn.answer && (
                  <ResultCard
                    answer={turn.answer}
                    canRefresh={canRefresh}
                    onRefreshCutoff={onRefreshCutoff}
                    onReadCitation={onReadCitation}
                  />
                )}
              </AssistantBlock>
            )}
          </div>
        );
      })}

      <div ref={bottomRef} />
    </div>
  );
}
