import { useState } from "react";
import { Check, ChevronDown, Copy, Database, RefreshCw } from "lucide-react";
import type { InvestigationAnswer } from "../types/api";

interface ResultCardProps {
  answer: InvestigationAnswer;
  canRefresh?: boolean;
  onRefreshCutoff?: (cutoffIso: string) => void;
}

export function ResultCard({
  answer,
  canRefresh = false,
  onRefreshCutoff,
}: ResultCardProps) {
  const [copied, setCopied] = useState(false);
  const [showRefresh, setShowRefresh] = useState(false);
  const [cutoffDate, setCutoffDate] = useState("");

  const rows = answer.rows ?? [];
  const columns = rows.length > 0 ? Object.keys(rows[0]) : [];

  const copyCsv = async () => {
    if (!rows.length) return;
    const header = columns.join(",");
    const body = rows
      .map((row) =>
        columns
          .map((col) => {
            const raw = row[col] ?? "";
            const str = String(raw);
            return str.includes(",") || str.includes('"')
              ? `"${str.replaceAll('"', '""')}"`
              : str;
          })
          .join(","),
      )
      .join("\n");
    await navigator.clipboard.writeText(`${header}\n${body}`);
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  if (answer.status !== "answered") {
    return (
      <div className="space-y-2 text-sm leading-relaxed text-zinc-700">
        {answer.message && <p>{answer.message}</p>}
      </div>
    );
  }

  return (
    <div className="space-y-3.5">
      {answer.message && (
        <p className="text-sm leading-relaxed text-zinc-700">{answer.message}</p>
      )}

      <div className="flex items-center justify-between gap-2">
        <h2 className="text-[11px] font-semibold uppercase tracking-wider text-stone-400">
          Results
        </h2>
        <div className="flex items-center gap-1.5">
          {rows.length > 0 && (
            <button
              type="button"
              onClick={copyCsv}
              className="inline-flex items-center gap-1 rounded-lg border border-stone-200 bg-white px-2.5 py-1 text-xs font-medium text-stone-600 transition hover:bg-stone-50 hover:text-zinc-900"
              title="Copy table as CSV"
            >
              {copied ? (
                <>
                  <Check className="h-3.5 w-3.5 text-emerald-700" />
                  <span>Copied</span>
                </>
              ) : (
                <>
                  <Copy className="h-3.5 w-3.5" />
                  <span>Copy CSV</span>
                </>
              )}
            </button>
          )}
          {canRefresh && onRefreshCutoff && (
            <button
              type="button"
              onClick={() => setShowRefresh((prev) => !prev)}
              className="inline-flex items-center gap-1 rounded-lg border border-stone-200 bg-white px-2.5 py-1 text-xs font-medium text-stone-600 transition hover:border-stone-300 hover:bg-stone-50 hover:text-zinc-900"
            >
              <RefreshCw className="h-3 w-3" />
              <span>Refresh cutoff</span>
            </button>
          )}
        </div>
      </div>

      {showRefresh && onRefreshCutoff && (
        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-stone-200 bg-stone-50/70 p-3 text-xs">
          <label htmlFor="refresh-cutoff" className="font-medium text-zinc-700">
            New UTC cutoff date:
          </label>
          <input
            id="refresh-cutoff"
            type="date"
            value={cutoffDate}
            onChange={(e) => setCutoffDate(e.target.value)}
            className="rounded-lg border border-stone-200 bg-white px-2.5 py-1 text-xs text-zinc-800"
          />
          <button
            type="button"
            disabled={!cutoffDate}
            onClick={() => {
              onRefreshCutoff(`${cutoffDate}T00:00:00Z`);
              setShowRefresh(false);
            }}
            className="rounded-lg bg-zinc-900 px-3 py-1 font-medium text-white transition hover:bg-zinc-800 disabled:opacity-40"
          >
            Run refresh
          </button>
        </div>
      )}

      {answer.summary && (
        <p className="text-sm leading-relaxed text-zinc-700">{answer.summary}</p>
      )}

      {rows.length > 0 ? (
        <div className="overflow-x-auto rounded-2xl border border-stone-200/90 bg-white shadow-2xs">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-stone-200/80 bg-stone-50/80">
                {columns.map((column) => {
                  const isNumeric = typeof rows[0][column] === "number";
                  return (
                    <th
                      key={column}
                      scope="col"
                      className={`px-3.5 py-2.5 font-semibold text-stone-600 ${
                        isNumeric ? "text-right" : "text-left"
                      }`}
                    >
                      {column.replaceAll("_", " ")}
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody className="divide-y divide-stone-100">
              {rows.map((record, idx) => (
                <tr key={idx} className="transition hover:bg-stone-50/70">
                  {columns.map((column) => {
                    const value = record[column];
                    const isNumeric = typeof value === "number";
                    return (
                      <td
                        key={column}
                        className={`px-3.5 py-2.5 text-zinc-700 ${
                          isNumeric ? "text-right font-mono tabular-nums" : ""
                        }`}
                      >
                        {value ?? "–"}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="rounded-xl border border-stone-200/80 bg-stone-50 px-3.5 py-2.5 text-xs text-stone-500">
          No rows matched this request.
        </p>
      )}

      <details className="group rounded-2xl border border-stone-200/80 bg-stone-50/60 px-4 py-3 text-xs">
        <summary className="flex cursor-pointer list-none items-center justify-between font-medium text-stone-600 select-none hover:text-zinc-900">
          <span className="inline-flex items-center gap-1.5">
            <Database className="h-3.5 w-3.5 text-[#08679f]" aria-hidden="true" />
            Calculation and evidence
          </span>
          <ChevronDown
            className="h-4 w-4 text-stone-400 transition-transform group-open:rotate-180"
            aria-hidden="true"
          />
        </summary>

        <div className="mt-3 space-y-2.5 border-t border-stone-200/70 pt-3 text-stone-600">
          {answer.dataset && (
            <p>
              Dataset <span className="font-mono text-zinc-800">{answer.dataset}</span> · Metric version{" "}
              <span className="font-mono text-zinc-800">{answer.metric_version}</span>
            </p>
          )}
          {answer.units && (
            <p>
              Units: <span className="font-medium text-zinc-800">{answer.units}</span>
            </p>
          )}
          {answer.evidence_ids && answer.evidence_ids.length > 0 && (
            <ul className="flex flex-wrap gap-1.5">
              {answer.evidence_ids.map((id) => (
                <li
                  key={id}
                  className="rounded-md border border-stone-200 bg-white px-2 py-0.5 font-mono text-[11px] text-zinc-700"
                >
                  {id}
                </li>
              ))}
            </ul>
          )}
          {answer.dates && (
            <pre className="overflow-x-auto rounded-xl border border-stone-200/80 bg-white p-2.5 font-mono text-[11px] text-zinc-700">
              {JSON.stringify(answer.dates, null, 2)}
            </pre>
          )}
          {answer.sql && (
            <pre className="overflow-x-auto rounded-xl border border-stone-200/80 bg-zinc-900 p-3 font-mono text-[11px] leading-relaxed text-zinc-100">
              {answer.sql}
            </pre>
          )}
        </div>
      </details>
    </div>
  );
}
