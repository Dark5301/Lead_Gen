"use client";

import { ExternalLink, Minus, Zap } from "lucide-react";
import { DuplicateLink } from "@/components/common/duplicate-link";
import { Dot, LeadStatusBadge, MaturityBadge, ScoreBadge } from "@/components/common/status-badges";
import { Badge } from "@/components/ui/badge";
import { cn } from "@/components/ui/cn";
import type { LeadRead } from "@/lib/api/schemas";
import { sizeText } from "@/lib/company";
import { domainHref, formatDateTime } from "@/lib/format";
import { CONTACT_TOKENS, isResearchingAgain } from "@/lib/status";

const COLUMNS = [
  "Company",
  "Domain",
  "Status",
  "Score",
  "Maturity",
  "Size",
  "Automation",
  "Pain points",
  "Contacts",
  "Created",
] as const;

interface LeadTableProps {
  leads: readonly LeadRead[];
  /** Search results are ordered by relevance and show their position. */
  ranked?: boolean;
  dimmed?: boolean;
  onOpen: (leadId: string) => void;
}

function Automation({ value }: { value: boolean | undefined }) {
  if (value === undefined) return <span className="text-muted-foreground">—</span>;
  const label = value ? "Needs automation" : "No automation need";
  const Icon = value ? Zap : Minus;
  return (
    <span title={label}>
      <Icon className={cn("size-4", value ? "text-amber-500" : "text-muted-foreground")} aria-hidden />
      <span className="sr-only">{label}</span>
    </span>
  );
}

function LeadRow({ lead, rank, onOpen }: { lead: LeadRead; rank: number | null; onOpen: (id: string) => void }) {
  const qualification = lead.qualification;
  const href = domainHref(lead.domain);
  const points = qualification?.pain_points_detected ?? [];
  const contacts = CONTACT_TOKENS[lead.contacts_status];
  const name = qualification?.company_name ?? lead.domain;
  const size = sizeText(lead);

  return (
    <tr
      tabIndex={0}
      onClick={() => onOpen(lead.id)}
      onKeyDown={(event) => {
        if (event.target === event.currentTarget && event.key === "Enter") onOpen(lead.id);
      }}
      className="h-11 cursor-pointer border-b transition-colors last:border-b-0 hover:bg-muted/60"
    >
      <td className="max-w-40 truncate px-2.5 font-medium" title={name}>
        {rank !== null ? <span className="mr-2 font-mono text-muted-foreground">{rank}</span> : null}
        {name}
        <DuplicateLink duplicate={lead.possible_duplicate_of} className="block truncate font-normal" />
      </td>
      <td className="max-w-44 px-2.5">
        {href ? (
          <a
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            onClick={(event) => event.stopPropagation()}
            className="inline-flex max-w-full items-center gap-1 font-mono hover:underline"
          >
            <span className="truncate">{lead.domain}</span>
            <ExternalLink className="size-3 shrink-0" aria-hidden />
          </a>
        ) : (
          <span className="font-mono">{lead.domain}</span>
        )}
      </td>
      <td className="px-2.5">
        <LeadStatusBadge status={lead.status} />
        {lead.failure_kind === "site_refused" ? (
          <span className="block text-xs text-muted-foreground">Site refused, check by hand</span>
        ) : null}
        {isResearchingAgain(lead.research_status) ? (
          <span className="block text-xs text-muted-foreground">Researching again</span>
        ) : null}
      </td>
      <td className="px-2.5">
        <ScoreBadge score={lead.ai_readiness_score} />
      </td>
      <td className="px-2.5">
        <MaturityBadge maturity={qualification?.estimated_tech_maturity ?? null} />
      </td>
      <td className="max-w-44 truncate px-2.5" title={size ?? undefined}>
        {size ?? <span className="text-muted-foreground">—</span>}
      </td>
      <td className="px-2.5">
        <Automation value={qualification?.needs_automation} />
      </td>
      <td className="px-2.5">
        <div className="flex max-w-60 items-center gap-1">
          {points.length === 0 ? <span className="text-muted-foreground">—</span> : null}
          {points.slice(0, 2).map((point) => (
            <Badge key={point} className="min-w-0 max-w-28">
              <span className="truncate">{point}</span>
            </Badge>
          ))}
          {points.length > 2 ? <Badge className="font-mono">+{points.length - 2}</Badge> : null}
        </div>
      </td>
      <td className="px-2.5">
        <span title={contacts.label} className="inline-flex">
          <Dot token={contacts} />
          <span className="sr-only">{contacts.label}</span>
        </span>
      </td>
      <td className="whitespace-nowrap px-2.5 font-mono text-muted-foreground">
        {formatDateTime(lead.created_at)}
      </td>
    </tr>
  );
}

export function LeadTable({ leads, ranked = false, dimmed = false, onOpen }: LeadTableProps) {
  return (
    <div className={cn("overflow-x-auto rounded-lg border bg-card", dimmed && "opacity-60")}>
      <table className="w-full min-w-[1080px] border-collapse text-left">
        <thead>
          <tr className="h-10 border-b text-xs text-muted-foreground">
            {COLUMNS.map((column) => (
              <th key={column} scope="col" className="whitespace-nowrap px-2.5 font-medium">
                {column}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {leads.map((lead, index) => (
            <LeadRow key={lead.id} lead={lead} rank={ranked ? index + 1 : null} onOpen={onOpen} />
          ))}
        </tbody>
      </table>
    </div>
  );
}
