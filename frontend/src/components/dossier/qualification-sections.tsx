"use client";

import { ExternalLink } from "lucide-react";
import { CopyButton } from "@/components/common/copy-button";
import { Badge } from "@/components/ui/badge";
import { Card, CardTitle } from "@/components/ui/card";
import { CollapsibleSection } from "@/components/ui/collapsible";
import type { CompanyQualification, SourceQuote } from "@/lib/api/schemas";

// Everything here is model output derived from web pages. It is rendered as
// plain React text only: no HTML, no markdown, no links built from it.

export function PitchCard({ pitch }: { pitch: string }) {
  return (
    <Card className="border-primary/40 bg-primary/5">
      <div className="flex items-center justify-between gap-3">
        <CardTitle>Pitch angle</CardTitle>
        <CopyButton value={pitch} label="Copy pitch" confirmation="Pitch copied" text="Copy" />
      </div>
      <p className="mt-2 whitespace-pre-wrap break-words text-[15px]">{pitch}</p>
    </Card>
  );
}

export function PainPoints({ points }: { points: readonly string[] }) {
  if (points.length === 0) return null;
  return (
    <Card>
      <CardTitle>Pain points</CardTitle>
      <ul className="mt-2 flex flex-wrap gap-1.5">
        {points.map((point) => (
          <li key={point}>
            <Badge className="whitespace-normal break-words">{point}</Badge>
          </li>
        ))}
      </ul>
    </Card>
  );
}

/** The hostname of an http(s) URL, or null for anything else (javascript:, data:, garbage). */
function safeSource(url: string | null): { href: string; host: string } | null {
  if (url === null) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return { href: parsed.href, host: parsed.host };
  } catch {
    return null;
  }
}

function QuoteMeta({ quote }: { quote: SourceQuote }) {
  const source = safeSource(quote.url);
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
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
      ) : (
        <span>Source not recorded</span>
      )}
      {quote.is_first_party === null ? null : (
        <Badge>{quote.is_first_party ? "First-party" : "Third-party"}</Badge>
      )}
    </div>
  );
}

export function SourceQuotes({ quotes }: { quotes: readonly SourceQuote[] }) {
  return (
    <Card>
      <CardTitle>Source quotes</CardTitle>
      <ol className="mt-3 space-y-3">
        {quotes.map((quote, index) => (
          <li key={index} className="flex gap-3">
            <span className="font-mono text-[13px] text-muted-foreground">{index + 1}</span>
            <div className="min-w-0 flex-1">
              <blockquote className="whitespace-pre-wrap break-words border-l-2 border-primary/50 pl-3">
                {quote.text}
              </blockquote>
              <QuoteMeta quote={quote} />
            </div>
            <CopyButton value={quote.text} label={`Copy quote ${index + 1}`} confirmation="Quote copied" />
          </li>
        ))}
      </ol>
    </Card>
  );
}

export function Reasoning({ qualification }: { qualification: CompanyQualification }) {
  return (
    <CollapsibleSection title="Reasoning">
      <p className="whitespace-pre-wrap break-words">{qualification.reasoning}</p>
    </CollapsibleSection>
  );
}
