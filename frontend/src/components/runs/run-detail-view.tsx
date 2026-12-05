"use client";

import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { ErrorState, RowSkeletons, errorMessage } from "@/components/common/states";
import { RunStatusBadge } from "@/components/common/status-badges";
import { Button } from "@/components/ui/button";
import { Card, CardTitle } from "@/components/ui/card";
import { useRun } from "@/lib/api/queries";
import type { RunInput } from "@/lib/api/schemas";
import { formatDateTime, processedPercent, totalLeads } from "@/lib/format";
import { isActiveRun } from "@/lib/status";
import { CountsLegend, LeadCountsBar } from "./lead-counts-bar";

const SEED_PREVIEW = 50;

function inputRows(input: RunInput): [string, string][] {
  if (input.mode === "seed") {
    const extra = input.seed_domains.length - SEED_PREVIEW;
    return [
      ["Mode", "Seed domains"],
      ["Max domains", String(input.max_domains)],
      ["Seeds", `${input.seed_domains.slice(0, SEED_PREVIEW).join(", ")}${extra > 0 ? ` +${extra}` : ""}`],
    ];
  }
  return [
    ["Mode", "Sector discovery"],
    ["Sector", input.sector],
    ["Region", input.region],
    ["Keywords", input.keywords.join(", ") || "—"],
    ["Company size", input.company_size ?? "Any"],
    ["Max domains", String(input.max_domains)],
  ];
}

function Rows({ rows }: { rows: [string, string][] }) {
  return (
    <dl className="mt-3 grid grid-cols-[140px_minmax(0,1fr)] gap-x-4 gap-y-1.5">
      {rows.map(([term, value]) => (
        <div key={term} className="contents">
          <dt className="text-muted-foreground">{term}</dt>
          <dd className="break-words">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function RunDetailView({ runId }: { runId: string }) {
  const query = useRun(runId);

  return (
    <div className="space-y-4">
      <Link href="/runs" className="inline-flex items-center gap-1 text-muted-foreground hover:text-foreground">
        <ArrowLeft className="size-4" aria-hidden /> Runs
      </Link>
      {query.isPending ? (
        <RowSkeletons rows={4} />
      ) : !query.data ? (
        <ErrorState message={errorMessage(query.error)} onRetry={() => void query.refetch()} />
      ) : (
        <>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-3">
              <h1 className="text-xl font-semibold">Run</h1>
              <span className="font-mono text-[13px] text-muted-foreground">{runId}</span>
              <RunStatusBadge status={query.data.run.status} />
            </div>
            <Button asChild>
              <Link href={`/leads?run_id=${runId}`}>View leads from this run</Link>
            </Button>
          </div>
          <Card className="space-y-4">
            <div className="flex items-baseline justify-between">
              <CardTitle>Progress</CardTitle>
              <p className="font-mono">
                {processedPercent(query.data.lead_counts)}% of {totalLeads(query.data.lead_counts)} processed
              </p>
            </div>
            <LeadCountsBar
              size="lg"
              counts={query.data.lead_counts}
              indeterminate={query.data.run.input_params.mode === "sector" && isActiveRun(query.data.run.status)}
            />
            <CountsLegend counts={query.data.lead_counts} />
          </Card>
          <Card>
            <CardTitle>Input</CardTitle>
            <Rows rows={inputRows(query.data.run.input_params)} />
            <Rows
              rows={[
                ["Created", formatDateTime(query.data.run.created_at)],
                ["Started", formatDateTime(query.data.run.started_at)],
                ["Finished", formatDateTime(query.data.run.finished_at)],
              ]}
            />
          </Card>
          {query.data.run.error ? (
            <Card role="alert" className="border-rose-400/40 bg-rose-400/10">
              <CardTitle>Error</CardTitle>
              <Rows
                rows={[
                  ["Type", query.data.run.error.error_type],
                  ["Stage", query.data.run.error.stage],
                  ["Message", query.data.run.error.message],
                  ["Attempt", String(query.data.run.error.attempt)],
                  ["At", formatDateTime(query.data.run.error.at)],
                ]}
              />
            </Card>
          ) : null}
        </>
      )}
    </div>
  );
}
