"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useForm, useWatch } from "react-hook-form";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Label, Textarea } from "@/components/ui/input";
import type { RunInput } from "@/lib/api/schemas";
import { RUN_DOMAIN_LIMIT } from "@/lib/run-limits";
import { parseSeeds } from "@/lib/seed-parse";
import { cn } from "@/components/ui/cn";
import { FieldError } from "./field-error";
import { seedFormSchema, type SeedFormValues } from "./forms";

export function SeedForm({ onSubmit, pending }: { onSubmit: (input: RunInput) => void; pending: boolean }) {
  const form = useForm<SeedFormValues>({
    resolver: zodResolver(seedFormSchema),
    defaultValues: { seeds: "" },
  });
  const seeds = useWatch({ control: form.control, name: "seeds" });
  const parsed = parseSeeds(seeds);
  const { errors } = form.formState;

  return (
    <form
      noValidate
      className="space-y-4"
      onSubmit={form.handleSubmit((values) =>
        onSubmit({
          mode: "seed",
          seed_domains: [...parseSeeds(values.seeds).entries],
        }),
      )}
    >
      <div className="space-y-1.5">
        <Label htmlFor="seeds">Seed domains</Label>
        <p id="seeds-limit" className="text-xs text-muted-foreground">
          Up to {RUN_DOMAIN_LIMIT} domains per run.
        </p>
        <Textarea
          id="seeds"
          className="font-mono text-[13px]"
          placeholder={"example.com\nanother.example, third.example"}
          spellCheck={false}
          aria-invalid={errors.seeds ? true : undefined}
          aria-describedby="seeds-limit seeds-summary"
          {...form.register("seeds")}
        />
        <p id="seeds-summary" className="text-xs text-muted-foreground" aria-live="polite">
          <span className={cn("font-mono", parsed.overLimit && "font-semibold text-rose-700 dark:text-rose-300")}>
            {parsed.entries.length} / {RUN_DOMAIN_LIMIT}
          </span>{" "}
          unique
          {parsed.duplicates > 0 ? ` · ${parsed.duplicates} ${parsed.duplicates === 1 ? "duplicate" : "duplicates"} removed` : ""}
          {parsed.overLimit ? ` · ${parsed.entries.length - RUN_DOMAIN_LIMIT} over the limit` : ""}
        </p>
        {parsed.preview.length > 0 ? (
          <ul className="flex flex-wrap gap-1.5" aria-label="Domain preview">
            {parsed.preview.map((entry) => (
              <li key={entry} className="max-w-full">
                <Badge className="max-w-full font-mono">
                  <span className="truncate">{entry}</span>
                </Badge>
              </li>
            ))}
            {parsed.hidden > 0 ? (
              <li>
                <Badge className="font-mono">+{parsed.hidden}</Badge>
              </li>
            ) : null}
          </ul>
        ) : null}
        <FieldError id="seeds-error" message={errors.seeds?.message} />
      </div>
      <Button type="submit" disabled={pending || parsed.overLimit}>
        {pending ? "Launching…" : "Launch run"}
      </Button>
    </form>
  );
}
