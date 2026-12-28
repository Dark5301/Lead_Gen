import { ArrowRight, ExternalLink } from "lucide-react";
import { LeadStatusBadge, ScoreBadge } from "@/components/common/status-badges";
import { Badge } from "@/components/ui/badge";
import { Card, CardTitle } from "@/components/ui/card";
import type { LeadDetail, LeadResearch, ResearchFact, ResearchPieceResult } from "@/lib/api/schemas";
import { formatDateTime, safeSource } from "@/lib/format";
import { PIECE_LABELS, PIECE_STATE_LABELS, creditsText } from "@/lib/research";
import type { LeadStatus } from "@/lib/status";

// Claims and quotes come from web pages and a model: plain text only.

function Fact({ fact }: { fact: ResearchFact }) {
  const source = safeSource(fact.url);
  return (
    <li className="space-y-1">
      <p className="break-words">{fact.claim}</p>
      <blockquote className="whitespace-pre-wrap break-words border-l-2 border-primary/50 pl-3 text-muted-foreground">
        {fact.quote}
      </blockquote>
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        {source ? (
          <a
            href={source.href}
            target="_blank"
            rel="noopener noreferrer nofollow"
            className="inline-flex items-center gap-1 font-mono hover:underline"
          >
            {source.host}
            <ExternalLink className="size-3" aria-hidden />
          </a>
        ) : null}
        <span>{fact.date === null ? "No date on the page" : `Page dated ${fact.date}`}</span>
        {fact.estimate ? <Badge>Estimate</Badge> : null}
        {fact.old ? <Badge>Old</Badge> : null}
      </div>
    </li>
  );
}

function Piece({ result }: { result: ResearchPieceResult }) {
  const hints = result.state === "not_found" && result.facts.length > 0;
  return (
    <li className="space-y-2 border-t pt-3 first:border-t-0 first:pt-0">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-medium">{PIECE_LABELS[result.piece]}</h3>
        <Badge>{PIECE_STATE_LABELS[result.state]}</Badge>
      </div>
      {hints ? <p className="text-muted-foreground">These pages give a hint, but do not settle it:</p> : null}
      {result.facts.length > 0 ? (
        <ul className="space-y-3">
          {result.facts.map((fact, index) => (
            <Fact key={index} fact={fact} />
          ))}
        </ul>
      ) : null}
    </li>
  );
}

function Verdict({ label, status, score }: { label: string; status: LeadStatus; score: number | null }) {
  return (
    <div>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="mt-1 flex items-center gap-2">
        <LeadStatusBadge status={status} />
        <ScoreBadge score={score} />
      </dd>
    </div>
  );
}

function BeforeAndAfter({ lead, research }: { lead: LeadDetail; research: LeadResearch }) {
  // A lead that qualified again is indexed shortly after; that is no other result.
  const after = research.status_after === "QUALIFIED" && lead.status === "INDEXED" ? lead.status : research.status_after;
  return (
    <dl className="flex flex-wrap items-end gap-4" aria-label="Result before and after">
      <Verdict label="Before" status={research.status_before} score={research.score_before} />
      <ArrowRight className="mb-1 size-4 text-muted-foreground" aria-hidden />
      <Verdict label="After researching again" status={after} score={research.score_after} />
    </dl>
  );
}

/** What the research found; nothing for a lead that never had this kind of research. */
export function ResearchSection({ lead }: { lead: LeadDetail }) {
  const research = lead.research;
  if (research === null) return null;
  return (
    <Card aria-label="Research" className="space-y-3">
      <div>
        <CardTitle>Research</CardTitle>
        <p className="mt-1 text-xs text-muted-foreground">
          {formatDateTime(research.created_at)}
          {research.credits_used === null ? "" : ` · ${creditsText(research.credits_used)} used`}
        </p>
      </div>
      {research.trigger === "again" ? <BeforeAndAfter lead={lead} research={research} /> : null}
      {research.cut_short ? (
        <p role="note" className="rounded-lg border border-amber-400/40 bg-amber-400/10 p-3">
          This research was cut short. You can research this company again.
        </p>
      ) : null}
      {research.pieces.length > 0 ? (
        <ul className="space-y-3">
          {research.pieces.map((result) => (
            <Piece key={result.piece} result={result} />
          ))}
        </ul>
      ) : null}
    </Card>
  );
}
