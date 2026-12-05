"use client";

import { X } from "lucide-react";
import { useState } from "react";
import { EmptyState, ErrorState, RowSkeletons, errorMessage } from "@/components/common/states";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/input";
import { useLeads, type LeadFilters } from "@/lib/api/queries";
import {
  CONTACT_STATUSES,
  CONTACT_TOKENS,
  LEAD_STATUSES,
  LEAD_TOKENS,
  type ContactStatus,
  type LeadStatus,
} from "@/lib/status";
import { ExportButton } from "./export-button";
import { LeadTable } from "./lead-table";
import { ScoreSelect } from "./score-select";
import type { LeadsUrlState } from "./url-state";

interface BrowsePanelProps {
  state: LeadsUrlState;
  update: (patch: Partial<LeadsUrlState>) => void;
  pending: boolean;
  onOpen: (leadId: string) => void;
}

/** Cursors of the pages visited so far. A change of filters starts over. */
function useCursorStack(key: string) {
  const [state, setState] = useState<{ key: string; cursors: string[] }>({ key, cursors: [] });
  const cursors = state.key === key ? state.cursors : [];
  return {
    cursor: cursors.at(-1) ?? null,
    page: cursors.length + 1,
    next: (cursor: string) => setState({ key, cursors: [...cursors, cursor] }),
    prev: () => setState({ key, cursors: cursors.slice(0, -1) }),
    reset: () => setState({ key, cursors: [] }),
  };
}

export function BrowsePanel({ state, update, pending, onOpen }: BrowsePanelProps) {
  const filters: LeadFilters = {
    status: state.status,
    minScore: state.minScore,
    contactsStatus: state.contactsStatus,
    runId: state.runId,
  };
  const stack = useCursorStack(JSON.stringify(filters));
  const query = useLeads(filters, stack.cursor, true);
  const items = query.data?.items ?? [];
  const nextCursor = query.isPlaceholderData ? null : (query.data?.next_cursor ?? null);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <Select
          aria-label="Lead status"
          value={state.status ?? ""}
          onChange={(event) => update({ status: (event.target.value || null) as LeadStatus | null })}
        >
          <option value="">Any status</option>
          {LEAD_STATUSES.map((status) => (
            <option key={status} value={status}>
              {LEAD_TOKENS[status].label}
            </option>
          ))}
        </Select>
        <ScoreSelect value={state.minScore} onChange={(minScore) => update({ minScore })} />
        <Select
          aria-label="Contacts status"
          value={state.contactsStatus ?? ""}
          onChange={(event) =>
            update({ contactsStatus: (event.target.value || null) as ContactStatus | null })
          }
        >
          <option value="">Any contacts</option>
          {CONTACT_STATUSES.map((status) => (
            <option key={status} value={status}>
              Contacts: {CONTACT_TOKENS[status].label}
            </option>
          ))}
        </Select>
        {state.runId ? (
          <Button variant="outline" size="sm" aria-label="Remove run filter" onClick={() => update({ runId: null })}>
            Run <span className="font-mono">{state.runId.slice(0, 8)}</span>
            <X aria-hidden />
          </Button>
        ) : null}
        <div className="ml-auto">
          <ExportButton filters={filters} />
        </div>
      </div>

      {query.isPending ? (
        <RowSkeletons rows={8} />
      ) : query.isError && items.length === 0 ? (
        <ErrorState message={errorMessage(query.error)} onRetry={() => void query.refetch()} />
      ) : items.length === 0 ? (
        <EmptyState title="No leads match these filters" />
      ) : (
        <LeadTable leads={items} onOpen={onOpen} dimmed={pending || query.isPlaceholderData} />
      )}

      <div className="flex items-center justify-end gap-2">
        <span className="mr-auto font-mono text-[13px] text-muted-foreground">Page {stack.page}</span>
        <Button variant="ghost" size="sm" disabled={stack.page === 1} onClick={stack.reset}>
          Reset
        </Button>
        <Button variant="outline" size="sm" disabled={stack.page === 1} onClick={stack.prev}>
          Prev
        </Button>
        <Button variant="outline" size="sm" disabled={!nextCursor} onClick={() => nextCursor && stack.next(nextCursor)}>
          Next
        </Button>
      </div>
    </div>
  );
}
