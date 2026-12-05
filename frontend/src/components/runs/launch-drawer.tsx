"use client";

import { useState } from "react";
import { toast } from "sonner";
import { Card } from "@/components/ui/card";
import { Segmented } from "@/components/ui/segmented";
import { Sheet } from "@/components/ui/sheet";
import { ApiError } from "@/lib/api/client";
import { useCreateRun } from "@/lib/api/queries";
import type { RunCreateResponse, RunInput } from "@/lib/api/schemas";
import { LaunchResult, RejectedInputs } from "./launch-result";
import { SectorForm } from "./sector-form";
import { SeedForm } from "./seed-form";

const MODES = [
  { value: "seed", label: "Seed domains" },
  { value: "sector", label: "Sector discovery" },
] as const;

type Mode = (typeof MODES)[number]["value"];

function LaunchError({ error }: { error: ApiError }) {
  let message = error.message;
  if (error.status === 403) message = "Request refused. This address is not in the console's allowed origins.";
  if (error.status === 413) message = "The request is too large. Split the list into smaller runs.";
  return (
    <div className="space-y-3">
      <Card role="alert" className="border-rose-400/40 bg-rose-400/10">
        <p className="font-medium">{message}</p>
        {error.fields.length > 0 ? (
          <ul className="mt-2 list-disc pl-5 text-[13px]">
            {error.fields.map((field, index) => (
              <li key={index}>
                <span className="font-mono">{field.loc.join(".")}</span>: {field.msg}
              </li>
            ))}
          </ul>
        ) : null}
      </Card>
      <RejectedInputs inputs={error.rejectedInputs} />
    </div>
  );
}

const isTransient = (error: ApiError) => error.status === 0 || error.status >= 500;

function LaunchPanel() {
  const [mode, setMode] = useState<Mode>("seed");
  const [result, setResult] = useState<{ data: RunCreateResponse; mode: Mode } | null>(null);
  const [failure, setFailure] = useState<ApiError | null>(null);
  const create = useCreateRun();

  function launch(input: RunInput) {
    setFailure(null);
    create.mutate(input, {
      onSuccess: (data) => setResult({ data, mode: input.mode }),
      onError: (error) => {
        if (!(error instanceof ApiError)) return;
        if (isTransient(error)) {
          // The API may have saved the run before failing, so never auto-retry.
          toast.error("Launch failed. Check the run list before retrying.", {
            action: { label: "Retry", onClick: () => launch(input) },
          });
        } else {
          setFailure(error);
        }
      },
    });
  }

  if (result) {
    return <LaunchResult result={result.data} mode={result.mode} onAgain={() => setResult(null)} />;
  }

  return (
    <div className="space-y-5">
      <Segmented label="Run type" value={mode} options={MODES} onChange={(next) => { setMode(next); setFailure(null); }} />
      {failure ? <LaunchError error={failure} /> : null}
      {mode === "seed" ? (
        <SeedForm onSubmit={launch} pending={create.isPending} />
      ) : (
        <SectorForm onSubmit={launch} pending={create.isPending} />
      )}
    </div>
  );
}

export function LaunchDrawer({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange} title="New run" widthClass="max-w-[520px]">
      <LaunchPanel />
    </Sheet>
  );
}
