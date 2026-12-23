import { useState } from "react";
import { Check, ChevronDown, Copy, Database, RefreshCw } from "lucide-react";
import type { EvidenceCitation, InvestigationAnswer } from "../types/api";

interface ResultCardProps {
  answer: InvestigationAnswer;
  canRefresh?: boolean;
  onRefreshCutoff?: (cutoffIso: string) => void;
  onReadCitation: (url: string) => Promise<EvidenceCitation>;
}

function csvCell(raw: string | number | null | undefined) {
  const value = String(raw ?? "");
  const formula = /^\s*[=+\-@\r\n\t]/.test(value) && !/^-?\d+(?:\.\d+)?$/.test(value);
  const safe = formula ? `'${value}` : value;
  return /[",\r\n]/.test(safe) ? `"${safe.replaceAll('"', '""')}"` : safe;
}

export function ResultCard({
  answer,
  canRefresh = false,
  onRefreshCutoff,
  onReadCitation,
}: ResultCardProps) {
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);
  const [showRefresh, setShowRefresh] = useState(false);
  const [cutoffDate, setCutoffDate] = useState("");
  const [sourceText, setSourceText] = useState("");

  const rows = answer.rows ?? [];
  const columns = rows.length > 0 ? Object.keys(rows[0]) : [];
  const evidenceClass = "rounded-md border border-[#e3e8ee] bg-[#f7fafc] px-2 py-0.5 font-mono text-[11px] text-[#08679f]";

  const readCitation = async (url: string) => {
    setSourceText("");
    try {
      const source = await onReadCitation(url);
      setSourceText(`Page ${source.page}\n${source.excerpt}`);
    } catch (error) {
      setSourceText(error instanceof Error ? error.message : "Evidence unavailable");
    }
  };

  const copyCsv = async () => {
    if (!rows.length) return;
    const header = columns.join(",");
    const body = rows.map((row) => columns.map((column) => csvCell(row[column])).join(",")).join("\n");
    setCopyError(false);
    try {
      await navigator.clipboard.writeText(`${header}\n${body}`);
    } catch {
      setCopyError(true);
      setCopied(false);
      return;
    }
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  if (answer.status !== "answered") {
    return (
      <div className="space-y-2 text-sm leading-relaxed text-[#425466]">
        {answer.message && <p>{answer.message}</p>}
      </div>
    );
  }

  return (
    <div className="space-y-3.5">
      {answer.message && (
        <p className="text-sm leading-relaxed text-[#425466]">{answer.message}</p>
      )}

      <div className="flex items-center justify-between gap-2">
        <h2 className="text-[11px] font-semibold uppercase tracking-wider text-[#697386]">
          Results
        </h2>
        <div className="flex items-center gap-1.5">
          {rows.length > 0 && (
            <button
              type="button"
              onClick={copyCsv}
              className="inline-flex items-center gap-1 rounded-lg border border-[#e3e8ee] bg-white px-2.5 py-1 text-xs font-medium text-[#425466] shadow-2xs transition hover:border-[#cfd7df] hover:text-[#0a2540]"
              title="Copy table as CSV"
            >
              {copied ? (
                <>
                  <Check className="h-3.5 w-3.5 text-[#08679f]" />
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
              className="inline-flex items-center gap-1 rounded-lg border border-[#e3e8ee] bg-white px-2.5 py-1 text-xs font-medium text-[#425466] shadow-2xs transition hover:border-[#2b96c0]/50 hover:text-[#0a2540]"
            >
              <RefreshCw className="h-3 w-3" />
              <span>Refresh cutoff</span>
            </button>
          )}
        </div>
      </div>

      {copyError && <p role="alert">Clipboard unavailable. Select and copy the table manually.</p>}
      {showRefresh && onRefreshCutoff && (
        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-[#e3e8ee] bg-[#f7fafc] p-3 text-xs">
          <label htmlFor="refresh-cutoff" className="font-medium text-[#0a2540]">
            New UTC cutoff date:
          </label>
          <input
            id="refresh-cutoff"
            type="date"
            value={cutoffDate}
            onChange={(e) => setCutoffDate(e.target.value)}
            className="rounded-lg border border-[#e3e8ee] bg-white px-2.5 py-1 text-xs text-[#0a2540]"
          />
          <button
            type="button"
            disabled={!cutoffDate}
            onClick={() => {
              onRefreshCutoff(`${cutoffDate}T00:00:00Z`);
              setShowRefresh(false);
            }}
            className="rounded-lg bg-[#08679f] px-3 py-1 font-medium text-white transition hover:bg-[#043f77] disabled:opacity-40"
          >
            Run refresh
          </button>
        </div>
      )}

      {answer.summary && (
        <p className="text-sm leading-relaxed text-[#425466]">{answer.summary}</p>
      )}

      {rows.length > 0 ? (
        <div className="stripe-card overflow-x-auto rounded-xl bg-white">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[#e3e8ee] bg-[#f7fafc]">
                {columns.map((column) => {
                  const isNumeric = typeof rows[0][column] === "number";
                  return (
                    <th
                      key={column}
                      scope="col"
                      className={`px-3.5 py-2.5 font-semibold text-[#425466] ${
                        isNumeric ? "text-right" : "text-left"
                      }`}
                    >
                      {column.replaceAll("_", " ")}
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody className="divide-y divide-[#eef2f6]">
              {rows.map((record, idx) => (
                <tr key={idx} className="transition hover:bg-[#f7fafc]/80">
                  {columns.map((column) => {
                    const value = record[column];
                    const isNumeric = typeof value === "number";
                    return (
                      <td
                        key={column}
                        className={`px-3.5 py-2.5 text-[#0a2540] ${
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
      ) : answer.sql ? (
        <p className="rounded-xl border border-[#e3e8ee] bg-[#f7fafc] px-3.5 py-2.5 text-xs text-[#697386]">
          No rows matched this request.
        </p>
      ) : null}

      <details className="group rounded-xl border border-[#e3e8ee] bg-white/90 px-4 py-3 text-xs shadow-2xs">
        <summary className="flex cursor-pointer list-none items-center justify-between font-medium text-[#425466] select-none hover:text-[#0a2540]">
          <span className="inline-flex items-center gap-1.5">
            <Database className="h-3.5 w-3.5 text-[#08679f]" aria-hidden="true" />
            Calculation and evidence
          </span>
          <ChevronDown
            className="h-4 w-4 text-[#8792a2] transition-transform group-open:rotate-180"
            aria-hidden="true"
          />
        </summary>

        <div className="mt-3 space-y-2.5 border-t border-[#e3e8ee] pt-3 text-[#425466]">
          {answer.units && (
            <p>
              Units: <span className="font-medium text-[#0a2540]">{answer.units}</span>
            </p>
          )}
          {answer.evidence_ids && answer.evidence_ids.length > 0 && (
            <ul className="flex flex-wrap gap-1.5">
              {answer.evidence_ids.map((id) => {
                const citation = answer.citations?.find((item) => item.id === id);
                return (
                  <li key={id}>
                    {citation ? (
                      <button type="button" className={evidenceClass} onClick={() => void readCitation(citation.url)}>
                        {id}
                      </button>
                    ) : (
                      <span className={evidenceClass}>{id}</span>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
          {sourceText && <p role="status" className="whitespace-pre-line">{sourceText}</p>}
          {answer.dates && (
            <pre className="overflow-x-auto rounded-lg border border-[#e3e8ee] bg-[#f7fafc] p-2.5 font-mono text-[11px] text-[#0a2540]">
              {JSON.stringify(answer.dates, null, 2)}
            </pre>
          )}
          {answer.sql && (
            <pre className="overflow-x-auto rounded-lg bg-[#0a2540] p-3 font-mono text-[11px] leading-relaxed text-[#e4eeed]">
              {answer.sql}
            </pre>
          )}
        </div>
      </details>
    </div>
  );
}
