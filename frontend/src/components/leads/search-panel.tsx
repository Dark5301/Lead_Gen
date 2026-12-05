"use client";

import { Search } from "lucide-react";
import { useState } from "react";
import { EmptyState, ErrorState, RowSkeletons, errorMessage } from "@/components/common/states";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/input";
import { useLeadSearch } from "@/lib/api/queries";
import { LeadTable } from "./lead-table";
import { ScoreSelect } from "./score-select";
import type { LeadsUrlState } from "./url-state";

const LIMITS = [10, 25, 50] as const;

interface SearchPanelProps {
  state: LeadsUrlState;
  update: (patch: Partial<LeadsUrlState>) => void;
  pending: boolean;
  onOpen: (leadId: string) => void;
}

export function SearchPanel({ state, update, pending, onOpen }: SearchPanelProps) {
  const [draft, setDraft] = useState({ from: state.q, text: state.q });
  // Back and forward navigation changes the URL; the box follows it.
  const text = draft.from === state.q ? draft.text : state.q;
  const [limit, setLimit] = useState<number>(10);
  const [tooShort, setTooShort] = useState(false);
  const query = useLeadSearch({ q: state.q, minScore: state.minScore, limit }, true);
  const items = query.data?.items ?? [];
  const searched = state.q.length >= 3;

  return (
    <div className="space-y-4">
      <form
        role="search"
        className="flex flex-wrap items-center gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          const q = text.trim();
          setTooShort(q.length < 3);
          if (q.length >= 3) update({ q });
        }}
      >
        <Input
          aria-label="Search query"
          aria-invalid={tooShort || undefined}
          className="max-w-xl flex-1"
          placeholder="Describe the companies you are looking for"
          maxLength={500}
          value={text}
          onChange={(event) => setDraft({ from: state.q, text: event.target.value })}
        />
        <ScoreSelect value={state.minScore} onChange={(minScore) => update({ minScore })} />
        <Select aria-label="Result limit" value={limit} onChange={(event) => setLimit(Number(event.target.value))}>
          {LIMITS.map((value) => (
            <option key={value} value={value}>
              Top {value}
            </option>
          ))}
        </Select>
        <Button type="submit">
          <Search aria-hidden /> Search
        </Button>
      </form>
      {tooShort ? (
        <p role="alert" className="text-xs text-rose-500">
          Enter at least 3 characters.
        </p>
      ) : null}

      {!searched ? (
        <EmptyState title="Search indexed leads">Results are ranked by relevance.</EmptyState>
      ) : query.isPending ? (
        <RowSkeletons />
      ) : query.isError && items.length === 0 ? (
        <ErrorState message={errorMessage(query.error)} onRetry={() => void query.refetch()} />
      ) : items.length === 0 ? (
        <EmptyState title="No matching leads" />
      ) : (
        <LeadTable leads={items} ranked onOpen={onOpen} dimmed={pending || query.isPlaceholderData} />
      )}
    </div>
  );
}
