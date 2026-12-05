"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useForm, useWatch } from "react-hook-form";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input, Label, Textarea } from "@/components/ui/input";
import type { RunInput } from "@/lib/api/schemas";
import { MAX_SEEDS, parseSeeds } from "@/lib/seed-parse";
import { FieldError } from "./field-error";
import { DEFAULT_MAX_DOMAINS, seedFormSchema, type SeedFormValues } from "./forms";

export function SeedForm({ onSubmit, pending }: { onSubmit: (input: RunInput) => void; pending: boolean }) {
  const form = useForm<SeedFormValues>({
    resolver: zodResolver(seedFormSchema),
    defaultValues: { seeds: "", max_domains: DEFAULT_MAX_DOMAINS },
  });
  const seeds = useWatch({ control: form.control, name: "seeds" });
  const maxDomains = useWatch({ control: form.control, name: "max_domains" });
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
          max_domains: values.max_domains,
        }),
      )}
    >
      <div className="space-y-1.5">
        <Label htmlFor="seeds">Seed domains</Label>
        <Textarea
          id="seeds"
          className="font-mono text-[13px]"
          placeholder={"example.com\nanother.example, third.example"}
          spellCheck={false}
          aria-invalid={errors.seeds ? true : undefined}
          aria-describedby="seeds-summary"
          {...form.register("seeds")}
        />
        <p id="seeds-summary" className="text-xs text-muted-foreground" aria-live="polite">
          <span className="font-mono">{parsed.entries.length}</span> / {MAX_SEEDS} unique
          {parsed.duplicates > 0 ? ` · ${parsed.duplicates} ${parsed.duplicates === 1 ? "duplicate" : "duplicates"} removed` : ""}
          {parsed.entries.length > maxDomains ? ` · only ${maxDomains} will be processed` : ""}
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
      <div className="space-y-1.5">
        <Label htmlFor="seed-max">Max domains</Label>
        <Input
          id="seed-max"
          type="number"
          min={1}
          max={500}
          className="w-32 font-mono"
          {...form.register("max_domains", { valueAsNumber: true })}
        />
        <FieldError id="seed-max-error" message={errors.max_domains?.message} />
      </div>
      <Button type="submit" disabled={pending}>
        {pending ? "Launching…" : "Launch run"}
      </Button>
    </form>
  );
}
