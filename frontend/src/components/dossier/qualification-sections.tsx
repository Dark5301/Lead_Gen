"use client";

import { CopyButton } from "@/components/common/copy-button";
import { Badge } from "@/components/ui/badge";
import { Card, CardTitle } from "@/components/ui/card";
import { CollapsibleSection } from "@/components/ui/collapsible";
import type { CompanyQualification } from "@/lib/api/schemas";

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

export function SourceQuotes({ quotes }: { quotes: readonly string[] }) {
  return (
    <Card>
      <CardTitle>Source quotes</CardTitle>
      <ol className="mt-3 space-y-3">
        {quotes.map((quote, index) => (
          <li key={quote} className="flex gap-3">
            <span className="font-mono text-[13px] text-muted-foreground">{index + 1}</span>
            <blockquote className="min-w-0 flex-1 whitespace-pre-wrap break-words border-l-2 border-primary/50 pl-3">
              {quote}
            </blockquote>
            <CopyButton value={quote} label={`Copy quote ${index + 1}`} confirmation="Quote copied" />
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
