"use client";

import { Dot } from "@/components/common/status-badges";
import { cn } from "@/components/ui/cn";
import { Tooltip } from "@/components/ui/tooltip";
import type { LeadCounts } from "@/lib/api/schemas";
import { COUNT_STAGES, totalLeads } from "@/lib/format";
import { LEAD_TOKENS } from "@/lib/status";

interface LeadCountsBarProps {
  counts: LeadCounts;
  /** A sector run still discovering has no total yet. */
  indeterminate?: boolean;
  size?: "sm" | "lg";
}

export function CountsLegend({ counts }: { counts: LeadCounts }) {
  return (
    <ul className="grid grid-cols-2 gap-x-6 gap-y-1 sm:grid-cols-3">
      {COUNT_STAGES.map(([key, status]) => (
        <li key={key} className="flex items-center gap-2">
          <Dot token={{ ...LEAD_TOKENS[status], pulse: false }} />
          <span>{LEAD_TOKENS[status].label}</span>
          <span className="ml-auto font-mono">{counts[key]}</span>
        </li>
      ))}
    </ul>
  );
}

export function LeadCountsBar({ counts, indeterminate = false, size = "sm" }: LeadCountsBarProps) {
  const total = totalLeads(counts);
  const height = size === "lg" ? "h-4" : "h-2";

  if (indeterminate && total === 0) {
    return (
      <div role="progressbar" aria-label="Discovering domains" className={cn("w-full overflow-hidden rounded-full bg-muted", height)}>
        <div className="h-full w-1/3 animate-indeterminate rounded-full bg-sky-400" />
      </div>
    );
  }

  return (
    <Tooltip content={<div className="w-64"><CountsLegend counts={counts} /></div>}>
      <div
        tabIndex={0}
        role="img"
        aria-label={`Lead stages: ${COUNT_STAGES.map(([key]) => `${counts[key]} ${key}`).join(", ")}`}
        className={cn("flex w-full overflow-hidden rounded-full bg-muted", height)}
      >
        {COUNT_STAGES.map(([key, status]) => (
          <div
            key={key}
            data-stage={key}
            className={cn("h-full transition-[width]", LEAD_TOKENS[status].dot)}
            style={{ width: total === 0 ? "0%" : `${(counts[key] / total) * 100}%` }}
          />
        ))}
      </div>
    </Tooltip>
  );
}
