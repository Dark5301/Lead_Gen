"use client";

import { useQueryClient } from "@tanstack/react-query";
import { LoaderCircle, RotateCw } from "lucide-react";
import { useEffect, useRef } from "react";
import { toast } from "sonner";
import { ConfirmDialog } from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api/client";
import { queryKeys, useRequestResearchAgain, useResearchAgainQueue, useSystem } from "@/lib/api/queries";
import type { LeadDetail, ResearchAgainQueue } from "@/lib/api/schemas";
import { creditsLeftText, creditsText } from "@/lib/research";
import { isActiveLead, isResearchingAgain, isSearchingContacts, researchErrorLabel } from "@/lib/status";

const REFUSALS: Readonly<Record<string, string>> = {
  "research in progress": "This company is already being researched again.",
  "contacts search in progress": "A contact search is in progress. Try again when it is finished.",
  "lead not finished": "The first research of this company is not finished.",
  "research again limit reached": "Too many companies are being researched again. Wait until one is finished.",
};

function refusalText(error: unknown): string {
  if (error instanceof ApiError && error.status === 409) {
    const known = REFUSALS[error.message];
    if (known) return known;
  }
  return "Could not start the research";
}

/** Why the button is off, or null when it may be used. */
function offReason(lead: LeadDetail, queue: ResearchAgainQueue | undefined, failed: boolean): string | null {
  if (isActiveLead(lead.status)) return "The first research of this company is not finished.";
  if (isSearchingContacts(lead.contacts_status)) {
    return "A contact search is in progress. Try again when it is finished.";
  }
  if (!queue) return failed ? "The research queue cannot be read right now." : "";
  if (queue.items.length >= queue.limit) {
    return `${queue.limit} companies are already being researched again, which is the most at one time. Wait until one is finished.`;
  }
  return null;
}

function InProgress({ lead, queue }: { lead: LeadDetail; queue: ResearchAgainQueue | undefined }) {
  const waiting = lead.research_status === "WAITING";
  return (
    <p role="status" className="flex items-center gap-2 text-muted-foreground">
      <LoaderCircle className={waiting ? "size-4" : "size-4 animate-spin"} aria-hidden />
      <span>
        {waiting && queue?.credits_short
          ? "Researching again: waiting for credits. It starts by itself after the daily reset."
          : waiting
            ? "Researching again: waiting to start."
            : "Researching again."}{" "}
        Until it is finished, this page shows the current result.
      </span>
    </p>
  );
}

export function ResearchAgain({ lead }: { lead: LeadDetail }) {
  const client = useQueryClient();
  const queue = useResearchAgainQueue();
  const { data: system } = useSystem();
  const request = useRequestResearchAgain(lead.id);

  const busy = isResearchingAgain(lead.research_status);
  const wasBusy = useRef(busy);
  useEffect(() => {
    if (wasBusy.current && !busy) {
      // The new result can bring other website contacts and another list entry.
      void client.invalidateQueries({ queryKey: queryKeys.contacts(lead.id) });
      void client.invalidateQueries({ queryKey: queryKeys.leads });
      void client.invalidateQueries({ queryKey: queryKeys.researchAgain });
    }
    wasBusy.current = busy;
  }, [busy, client, lead.id]);

  if (busy) return <InProgress lead={lead} queue={queue.data} />;

  const off = offReason(lead, queue.data, queue.isError);
  const button = (
    <Button variant="outline" size="sm" disabled={off !== null || request.isPending}>
      <RotateCw aria-hidden /> {request.isPending ? "Requesting…" : "Research again"}
    </Button>
  );

  return (
    <div className="space-y-2">
      {lead.research_status === "FAILED" ? (
        <p role="note" className="rounded-lg border border-amber-400/40 bg-amber-400/10 p-3">
          The last attempt to research this company again did not work: {researchErrorLabel(lead.research_error_type)}.
          The result on this page is unchanged.
        </p>
      ) : null}
      {off === null && queue.data ? (
        <ConfirmDialog
          title={`Research ${lead.domain} again?`}
          description={
            <>
              This can cost up to {creditsText(queue.data.max_credits)}. {creditsLeftText(system?.meta)}
              {queue.data.credits_short ? " That is not enough, so it waits for the daily reset." : ""} The current
              result stays until the new one is ready.
            </>
          }
          confirmLabel="Research again"
          confirmVariant="default"
          onConfirm={() => request.mutate(undefined, { onError: (error) => toast.error(refusalText(error)) })}
          trigger={button}
        />
      ) : (
        button
      )}
      {off ? (
        <p role="note" className="text-muted-foreground">
          {off}
        </p>
      ) : null}
    </div>
  );
}
