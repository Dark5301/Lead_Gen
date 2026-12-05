"use client";

import Link from "next/link";
import { CopyButton } from "@/components/common/copy-button";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { CollapsibleSection } from "@/components/ui/collapsible";
import type { RunCreateResponse } from "@/lib/api/schemas";

export function RejectedInputs({ inputs }: { inputs: readonly string[] }) {
  if (inputs.length === 0) return null;
  return (
    <CollapsibleSection title={`Rejected inputs (${inputs.length})`}>
      <div className="space-y-2">
        <CopyButton value={inputs.join("\n")} label="Copy all rejected inputs" confirmation="Rejected inputs copied" text="Copy all" />
        <ul className="max-h-56 overflow-y-auto font-mono text-[13px]">
          {inputs.map((input, index) => (
            <li key={`${index}-${input}`} className="break-all">
              {input}
            </li>
          ))}
        </ul>
      </div>
    </CollapsibleSection>
  );
}

export function LaunchResult({
  result,
  mode,
  onAgain,
}: {
  result: RunCreateResponse;
  mode: "seed" | "sector";
  onAgain: () => void;
}) {
  return (
    <div className="space-y-4" role="status">
      <Card className="border-emerald-400/40 bg-emerald-400/10">
        <p className="font-semibold">Run accepted</p>
        <p className="mt-1 text-muted-foreground">
          {mode === "seed" ? (
            <>
              <span className="font-mono">{result.accepted_count}</span> domains queued for processing.
            </>
          ) : (
            "Discovery is queued. Domains appear as they are found."
          )}
        </p>
      </Card>
      <RejectedInputs inputs={result.rejected_inputs} />
      <div className="flex gap-2">
        <Button asChild>
          <Link href={`/runs/${result.run_id}`}>View run</Link>
        </Button>
        <Button variant="outline" onClick={onAgain}>
          Launch another
        </Button>
      </div>
    </div>
  );
}
