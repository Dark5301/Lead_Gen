"use client";

import { TriangleAlert, Wallet } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/components/ui/cn";
import { Popover } from "@/components/ui/popover";
import { Tooltip } from "@/components/ui/tooltip";
import { useSystem } from "@/lib/api/queries";
import type { BudgetUsage, SystemStatus } from "@/lib/api/schemas";
import { formatDateTime } from "@/lib/format";

type Level = "ok" | "warn" | "down" | "off" | "unknown";

const LEVEL_CLASS: Record<Level, string> = {
  ok: "bg-emerald-400",
  warn: "bg-amber-400",
  down: "bg-rose-400",
  off: "bg-zinc-500",
  unknown: "border border-dashed border-zinc-400",
};

const METER_LABELS: Record<BudgetUsage["meter"], string> = {
  hunter_search: "Hunter search credits",
  hunter_verify: "Hunter verifications",
  tavily: "Tavily",
  llm: "LLM requests",
};

export function contactsHealth(data: SystemStatus | undefined): { level: Level; text: string } {
  const meta = data?.meta;
  if (!meta) return { level: "unknown", text: data?.meta_error ?? "Status unknown" };
  if (!meta.contacts_enabled) return { level: "off", text: "Contact discovery is disabled" };
  const search = meta.budgets?.find((budget) => budget.meter === "hunter_search");
  if (!meta.budgets) return { level: "warn", text: "Enabled; budgets cannot be read" };
  if (search && (search.halted || (search.cap !== null && search.used >= search.cap))) {
    return { level: "warn", text: "Search budget used up; searches are deferred" };
  }
  return { level: "ok", text: "Contact discovery is enabled" };
}

function HealthDot({ name, level, text }: { name: string; level: Level; text: string }) {
  return (
    <Tooltip content={text}>
      <span tabIndex={0} className="flex items-center gap-1.5 rounded text-xs text-muted-foreground">
        <span aria-hidden className={cn("size-2 rounded-full", LEVEL_CLASS[level])} />
        {name}
        <span className="sr-only">: {text}</span>
      </span>
    </Tooltip>
  );
}

function BudgetList({ data }: { data: SystemStatus | undefined }) {
  const budgets = data?.meta?.budgets;
  if (!budgets) return <p className="text-muted-foreground">Budgets are not available.</p>;
  return (
    <div className="space-y-3">
      <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Daily budgets (UTC)
      </p>
      <ul className="space-y-2">
        {budgets.map((budget) => (
          <li key={budget.meter} className="flex items-center justify-between gap-3">
            <span>{METER_LABELS[budget.meter]}</span>
            <span className="font-mono text-[13px]">
              {budget.used} / {budget.cap ?? "∞"}
              {budget.halted ? <span className="ml-2 text-amber-500">halted</span> : null}
            </span>
          </li>
        ))}
      </ul>
      {budgets[0] ? (
        <p className="text-xs text-muted-foreground">Resets {formatDateTime(budgets[0].resets_at)}</p>
      ) : null}
      <p className="break-all text-xs text-muted-foreground">
        {data.meta?.environment} · v{data.meta?.version} · {data.meta?.llm_model}
      </p>
    </div>
  );
}

export function HealthStrip() {
  const { data, isError } = useSystem();
  const api: Level = isError ? "down" : !data ? "unknown" : data.api === "up" ? "ok" : "down";
  const db: Level = isError || !data || data.db === "unknown" ? "unknown" : data.db === "up" ? "ok" : "down";
  const contacts = contactsHealth(isError ? undefined : data);
  const text = (level: Level) => (level === "ok" ? "Healthy" : level === "down" ? "Unreachable" : "Unknown");

  return (
    <div className="flex items-center gap-4">
      <HealthDot name="API" level={api} text={text(api)} />
      <HealthDot name="DB" level={db} text={db === "down" ? "Not ready" : text(db)} />
      <HealthDot name="Contacts" level={contacts.level} text={contacts.text} />
      <Popover
        trigger={
          <Button variant="outline" size="sm">
            <Wallet aria-hidden /> Budgets
          </Button>
        }
      >
        <BudgetList data={data} />
      </Popover>
    </div>
  );
}

export function ApiBanner() {
  const { data, isError } = useSystem();
  if (!isError && data?.api !== "down") return null;
  return (
    <div role="alert" className="flex items-center gap-2 border-b border-rose-400/40 bg-rose-400/15 px-4 py-2 lg:px-6">
      <TriangleAlert className="size-4 text-rose-500" aria-hidden />
      API unreachable — retrying
    </div>
  );
}
