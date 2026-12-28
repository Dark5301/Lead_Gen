"use client";

import { ExternalLink } from "lucide-react";
import { DuplicateLink } from "@/components/common/duplicate-link";
import { ContactStatusBadge, LeadStatusBadge, MaturityBadge, ScoreBadge } from "@/components/common/status-badges";
import { ErrorState, RowSkeletons, errorMessage } from "@/components/common/states";
import { useLeadDetail, useSystem } from "@/lib/api/queries";
import type { LeadDetail } from "@/lib/api/schemas";
import { domainHref, formatDateTime } from "@/lib/format";
import { CompanySection, RejectionReasons } from "./company-section";
import { ContactsPanel } from "./contacts-panel";
import { ErrorLogs } from "./error-logs";
import { ResearchAgain } from "./research-again";
import { ResearchSection } from "./research-section";
import { PainPoints, PitchCard, Reasoning, SourceQuotes } from "./qualification-sections";

function Header({ lead }: { lead: LeadDetail }) {
  const href = domainHref(lead.domain);
  return (
    <header className="space-y-2">
      <h1 className="break-words text-xl font-semibold">{lead.qualification?.company_name ?? lead.domain}</h1>
      {href ? (
        <a href={href} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 font-mono text-[13px] hover:underline">
          {lead.domain}
          <ExternalLink className="size-3" aria-hidden />
        </a>
      ) : (
        <p className="font-mono text-[13px]">{lead.domain}</p>
      )}
      <DuplicateLink duplicate={lead.possible_duplicate_of} className="block text-sm" />
      <div className="flex flex-wrap items-center gap-2">
        <LeadStatusBadge status={lead.status} />
        <ScoreBadge score={lead.ai_readiness_score} />
        <MaturityBadge maturity={lead.qualification?.estimated_tech_maturity ?? null} />
        <ContactStatusBadge status={lead.contacts_status} />
      </div>
      <p className="text-xs text-muted-foreground">
        Created {formatDateTime(lead.created_at)} · {lead.attempt_count} {lead.attempt_count === 1 ? "attempt" : "attempts"}
        {lead.model_name ? ` · ${lead.model_name}` : ""}
        {lead.prompt_version ? ` · prompt ${lead.prompt_version}` : ""}
      </p>
    </header>
  );
}

export function LeadDossier({ leadId }: { leadId: string }) {
  const query = useLeadDetail(leadId);
  const { data: system } = useSystem();

  if (query.isPending) return <RowSkeletons rows={5} />;
  if (!query.data) {
    return <ErrorState message={errorMessage(query.error)} onRetry={() => void query.refetch()} />;
  }

  const lead = query.data;
  const qualification = lead.qualification;

  return (
    <article className="space-y-4">
      <Header lead={lead} />
      {lead.failure_kind === "site_refused" ? (
        <p role="note" className="rounded-lg border border-amber-400/40 bg-amber-400/10 p-3">
          <strong>Site refused, check by hand.</strong> This company&apos;s website does not let us read it.
        </p>
      ) : null}
      <ResearchAgain lead={lead} />
      <RejectionReasons lead={lead} />
      <CompanySection lead={lead} />
      <ResearchSection lead={lead} />
      {qualification ? (
        <>
          {qualification.personalized_pitch_angle !== null ? (
            <PitchCard pitch={qualification.personalized_pitch_angle} />
          ) : null}
          <PainPoints points={qualification.pain_points_detected} />
          <SourceQuotes quotes={qualification.source_quotes} />
          <Reasoning qualification={qualification} />
        </>
      ) : (
        <p className="text-muted-foreground">This lead has no qualification yet.</p>
      )}
      <ContactsPanel
        leadId={leadId}
        leadStatus={lead.status}
        contactsEnabled={system?.meta?.contacts_enabled ?? null}
        duplicateOf={lead.possible_duplicate_of?.domain ?? null}
      />
      <ErrorLogs entries={lead.error_logs} />
    </article>
  );
}
