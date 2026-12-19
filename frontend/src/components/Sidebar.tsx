import { useMemo } from "react";
import { LogOut, PanelLeftClose, Plus } from "lucide-react";
import type { ConversationSummary, UserProfile } from "../types/api";
import { groupHistoryByDate } from "../lib/api";

interface SidebarProps {
  open: boolean;
  onToggle: () => void;
  entries: ConversationSummary[];
  selectedId: string | null;
  busy: boolean;
  user: UserProfile;
  onSelect: (id: string) => void;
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
          className="fixed inset-0 z-30 bg-[#0a2540]/20 backdrop-blur-[1px] lg:hidden"
        />
      )}

      <aside
        aria-label="Investigation history"
        inert={!open}
        className={`fixed inset-y-0 left-0 z-40 flex flex-col overflow-hidden border-[#e3e8ee] bg-[#f7fafc] transition-all duration-200 ease-out lg:static ${
          open
            ? "w-64 translate-x-0 border-r"
            : "w-64 -translate-x-full lg:w-0 lg:translate-x-0 lg:border-r-0"
        }`}
      >
        <div className="flex w-64 items-center justify-between px-4 pt-3.5 pb-2.5">
          <span className="text-sm font-semibold tracking-[-0.015em] text-[#0a2540]">
            Finlytics
          </span>
          <button
            type="button"
            onClick={onToggle}
            aria-label="Hide sidebar"
            title="Hide sidebar"
            className="rounded-lg p-1.5 text-[#697386] transition hover:bg-[#e3e8ee]/60 hover:text-[#0a2540]"
          >
            <PanelLeftClose className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <div className="w-64 px-3 pb-3">
          <button
            type="button"
            disabled={busy}
            onClick={onNewInvestigation}
            className="group flex w-full items-center gap-2 rounded-xl border border-[#e3e8ee] bg-white px-3 py-2 text-xs font-medium text-[#0a2540] shadow-2xs transition hover:border-[#08679f] hover:bg-[#08679f] hover:text-white disabled:opacity-50"
          >
            <Plus className="h-3.5 w-3.5 text-[#08679f] transition group-hover:text-white" aria-hidden="true" />
            <span>New investigation</span>
          </button>
        </div>

        <nav
          aria-label="Recent investigations"
          className="thin-scroll w-64 flex-1 overflow-y-auto px-3 py-1"
        >
          {grouped.length === 0 ? (
            <p className="px-2 py-4 text-xs text-[#697386]">
              No investigations yet.
            </p>
          ) : (
            <div className="space-y-5">
              {grouped.map((group) => (
                <div key={group.label}>
                  <h2 className="px-2 pb-1.5 text-[10px] font-semibold uppercase tracking-wider text-[#8792a2]">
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
                            title={entry.title}
                            onClick={() => onSelect(entry.id)}
                            className={`block w-full truncate rounded-lg px-2.5 py-1.5 text-left text-xs transition ${
                              active
                                ? "bg-[#e4eeed] font-medium text-[#0a2540]"
                                : "text-[#425466] hover:bg-[#e3e8ee]/60 hover:text-[#0a2540]"
                            }`}
                          >
                            {entry.title}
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

        <div className="w-64 border-t border-[#e3e8ee] p-3">
          <div className="flex items-center gap-2.5 rounded-xl px-2 py-1.5">
            <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-[#08679f] text-[11px] font-semibold text-white">
              {user.initials}
            </div>
            <div className="min-w-0 flex-1">
              <p className="truncate text-xs font-medium text-[#0a2540]">
                {user.name}
              </p>
              <p className="truncate text-[11px] text-[#697386]">
                {user.email ?? `@${user.username}`}
              </p>
            </div>
            <button
              type="button"
              onClick={onSignOut}
              aria-label="Sign out"
              title="Sign out"
              className="rounded-lg p-1.5 text-[#697386] transition hover:bg-[#e3e8ee]/60 hover:text-[#08679f]"
            >
              <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          </div>
        </div>
      </aside>
    </>
  );
}
