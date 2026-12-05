import Link from "next/link";
import { RunStatusBadge } from "@/components/common/status-badges";
import { Badge } from "@/components/ui/badge";
import type { RunListItem } from "@/lib/api/schemas";
import { formatDateTime, processedPercent, totalLeads } from "@/lib/format";
import { isActiveRun } from "@/lib/status";
import { LeadCountsBar } from "./lead-counts-bar";

export function RunRow({ run }: { run: RunListItem }) {
  return (
    <li className="relative grid min-h-11 grid-cols-1 items-center gap-x-4 gap-y-2 border-b px-4 py-3 transition-colors last:border-b-0 hover:bg-muted/60 md:grid-cols-[minmax(0,2fr)_auto_minmax(0,2fr)_auto]">
      <div className="min-w-0">
        {/* The stretched link makes the whole row clickable. */}
        <Link href={`/runs/${run.id}`} className="block truncate font-medium after:absolute after:inset-0">
          {run.label}
        </Link>
        <p className="text-xs text-muted-foreground">
          {run.mode === "seed" ? "Seed" : "Sector"} · max <span className="font-mono">{run.max_domains}</span> ·{" "}
          {formatDateTime(run.created_at)}
        </p>
      </div>
      <div className="flex items-center gap-2">
        <RunStatusBadge status={run.status} />
        {run.error_type ? (
          <Badge className="border-rose-400/40 bg-rose-400/10 font-mono text-rose-800 dark:text-rose-300">
            {run.error_type}
          </Badge>
        ) : null}
      </div>
      <div className="relative z-10">
        <LeadCountsBar
          counts={run.lead_counts}
          indeterminate={run.mode === "sector" && isActiveRun(run.status)}
        />
      </div>
      <p className="text-right font-mono text-[13px] text-muted-foreground">
        {processedPercent(run.lead_counts)}% of {totalLeads(run.lead_counts)}
      </p>
    </li>
  );
}
