"use client";

import { Plus } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { useState, useTransition } from "react";
import { EmptyState, ErrorState, RowSkeletons, errorMessage } from "@/components/common/states";
import { Button } from "@/components/ui/button";
import { cn } from "@/components/ui/cn";
import { Segmented } from "@/components/ui/segmented";
import { useRuns } from "@/lib/api/queries";
import { RUN_STATUSES, RUN_TOKENS, type RunStatus } from "@/lib/status";
import { LaunchDrawer } from "./launch-drawer";
import { RunRow } from "./run-row";

const FILTERS = [
  { value: "ALL", label: "All" },
  ...RUN_STATUSES.map((status) => ({ value: status, label: RUN_TOKENS[status].label })),
] as const;

type Filter = "ALL" | RunStatus;

export function RunsView() {
  const router = useRouter();
  const open = useSearchParams().get("new") === "1";
  const [filter, setFilter] = useState<Filter>("ALL");
  const [switching, startTransition] = useTransition();
  const runs = useRuns(filter === "ALL" ? null : filter);
  const items = runs.data?.pages.flatMap((page) => page.items) ?? [];

  const setOpen = (next: boolean) => router.replace(next ? "/runs?new=1" : "/runs", { scroll: false });

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-xl font-semibold">Runs</h1>
        <Button onClick={() => setOpen(true)}>
          <Plus aria-hidden /> New run
        </Button>
      </div>
      <Segmented<Filter>
        label="Filter runs by status"
        value={filter}
        options={FILTERS}
        onChange={(next) => startTransition(() => setFilter(next))}
      />
      {runs.isPending ? (
        <RowSkeletons />
      ) : runs.isError && items.length === 0 ? (
        <ErrorState message={errorMessage(runs.error)} onRetry={() => void runs.refetch()} />
      ) : items.length === 0 ? (
        <EmptyState title="No runs yet">Launch a run to start finding leads.</EmptyState>
      ) : (
        <ul className={cn("overflow-hidden rounded-lg border bg-card", (switching || runs.isPlaceholderData) && "opacity-60")}>
          {items.map((run) => (
            <RunRow key={run.id} run={run} />
          ))}
        </ul>
      )}
      {runs.hasNextPage ? (
        <div className="flex justify-center">
          <Button variant="outline" disabled={runs.isFetchingNextPage} onClick={() => void runs.fetchNextPage()}>
            {runs.isFetchingNextPage ? "Loading…" : "Load older"}
          </Button>
        </div>
      ) : null}
      <LaunchDrawer open={open} onOpenChange={setOpen} />
    </div>
  );
}
