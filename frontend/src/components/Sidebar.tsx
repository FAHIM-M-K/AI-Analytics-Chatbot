import { useMemo } from "react";
import { LogOut, PanelLeftClose, Plus } from "lucide-react";
import type { InvestigationSummary, UserProfile } from "../types/api";
import { groupHistoryByDate } from "../lib/api";

interface SidebarProps {
  open: boolean;
  onToggle: () => void;
  entries: InvestigationSummary[];
  selectedId: string | null;
  busy: boolean;
  user: UserProfile;
  onSelect: (id: string, question: string) => void;
  onNewInvestigation: () => void;
  onSignOut: () => void;
}

export function Sidebar({
  open,
  onToggle,
  entries,
  selectedId,
  busy,
  user,
  onSelect,
  onNewInvestigation,
  onSignOut,
}: SidebarProps) {
  const grouped = useMemo(() => groupHistoryByDate(entries), [entries]);

  return (
    <>
      {open && (
        <button
          type="button"
          aria-label="Close history"
          onClick={onToggle}
          className="fixed inset-0 z-30 bg-zinc-950/20 backdrop-blur-[1px] lg:hidden"
        />
      )}

      <aside
        aria-label="Investigation history"
        inert={!open}
        className={`fixed inset-y-0 left-0 z-40 flex flex-col overflow-hidden border-zinc-200/80 bg-[#f6f9f9] transition-all duration-200 ease-out lg:static ${
          open
            ? "w-64 translate-x-0 border-r"
            : "w-64 -translate-x-full lg:w-0 lg:translate-x-0 lg:border-r-0"
        }`}
      >
        {/* Top Row with Sidebar Hide Button */}
        <div className="flex w-64 items-center justify-between px-4 pt-3.5 pb-2.5">
          <span className="text-sm font-semibold tracking-tight text-zinc-900">
            Finlytics
          </span>
          <button
            type="button"
            onClick={onToggle}
            aria-label="Hide sidebar"
            title="Hide sidebar"
            className="rounded-lg p-1.5 text-stone-400 transition hover:bg-stone-200/60 hover:text-zinc-900"
          >
            <PanelLeftClose className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        {/* New Chat */}
        <div className="w-64 px-3 pb-3">
          <button
            type="button"
            disabled={busy}
            onClick={onNewInvestigation}
            className="flex w-full items-center gap-2 rounded-xl border border-zinc-200/90 bg-white px-3 py-2 text-xs font-medium text-zinc-800 shadow-2xs transition hover:border-zinc-300 hover:bg-zinc-50 disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5 text-zinc-700" aria-hidden="true" />
            <span>New Chat</span>
          </button>
        </div>

        {/* History List */}
        <nav
          aria-label="Recent investigations"
          className="thin-scroll w-64 flex-1 overflow-y-auto px-3 py-1"
        >
          {grouped.length === 0 ? (
            <p className="px-2 py-4 text-xs text-stone-400">
              No investigations yet.
            </p>
          ) : (
            <div className="space-y-5">
              {grouped.map((group) => (
                <div key={group.label}>
                  <h2 className="px-2 pb-1.5 text-[10px] font-semibold uppercase tracking-wider text-stone-400">
                    {group.label}
                  </h2>
                  <ul className="space-y-0.5">
                    {group.items.map((entry) => {
                      const active = entry.id === selectedId;
                      return (
                        <li key={entry.id}>
                          <button
                            type="button"
                            disabled={busy}
                            data-investigation={entry.id}
                            aria-current={active ? "true" : "false"}
                            title={entry.question}
                            onClick={() => onSelect(entry.id, entry.question)}
                            className={`block w-full truncate rounded-lg px-2.5 py-1.5 text-left text-xs transition ${
                              active
                                ? "bg-[#e4eeed] font-medium text-[#0d0c08]"
                                : "text-zinc-600 hover:bg-[#e4eeed]/50 hover:text-[#0d0c08]"
                            }`}
                          >
                            {entry.question}
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                </div>
              ))}
            </div>
          )}
        </nav>

        {/* Bottom-left User Profile & Sign Out */}
        <div className="w-64 border-t border-stone-200/70 p-3">
          <div className="flex items-center gap-2.5 rounded-xl px-2 py-1.5">
            <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[#08679f] text-[11px] font-semibold text-white">
              {user.initials}
            </div>
            <div className="min-w-0 flex-1">
              <p className="truncate text-xs font-medium text-zinc-900">
                {user.name}
              </p>
              <p className="truncate text-[11px] text-zinc-400">
                {user.email ?? `@${user.username}`}
              </p>
            </div>
            <button
              type="button"
              onClick={onSignOut}
              aria-label="Sign out"
              title="Sign out"
              className="rounded-lg p-1.5 text-zinc-400 transition hover:bg-zinc-200/60 hover:text-zinc-900"
            >
              <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      </aside>
    </>
  );
}
