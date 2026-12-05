"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { Controller, useForm } from "react-hook-form";
import { Button } from "@/components/ui/button";
import { Input, Label, Select } from "@/components/ui/input";
import type { RunInput } from "@/lib/api/schemas";
import { FieldError } from "./field-error";
import { DEFAULT_MAX_DOMAINS, sectorFormSchema, type SectorFormValues } from "./forms";
import { TagInput } from "./tag-input";

export function SectorForm({ onSubmit, pending }: { onSubmit: (input: RunInput) => void; pending: boolean }) {
  const form = useForm<SectorFormValues>({
    resolver: zodResolver(sectorFormSchema),
    defaultValues: { sector: "", region: "", keywords: [], company_size: "", max_domains: DEFAULT_MAX_DOMAINS },
  });
  const { errors } = form.formState;

  return (
    <form
      noValidate
      className="space-y-4"
      onSubmit={form.handleSubmit((values) =>
        onSubmit({
          mode: "sector",
          sector: values.sector,
          region: values.region,
          keywords: values.keywords,
          company_size: values.company_size === "" ? null : values.company_size,
          max_domains: values.max_domains,
        }),
      )}
    >
      <div className="space-y-1.5">
        <Label htmlFor="sector">Sector</Label>
        <Input id="sector" aria-invalid={errors.sector ? true : undefined} {...form.register("sector")} />
        <FieldError id="sector-error" message={errors.sector?.message} />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="region">Region</Label>
        <Input id="region" aria-invalid={errors.region ? true : undefined} {...form.register("region")} />
        <FieldError id="region-error" message={errors.region?.message} />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="keywords">Keywords</Label>
        <Controller
          control={form.control}
          name="keywords"
          render={({ field }) => <TagInput id="keywords" value={field.value} onChange={field.onChange} />}
        />
      </div>
      <div className="flex flex-wrap gap-4">
        <div className="space-y-1.5">
          <Label htmlFor="company-size">Company size</Label>
          <Select id="company-size" {...form.register("company_size")}>
            <option value="">Any</option>
            <option value="smb">Small business</option>
            <option value="mid_market">Mid-market</option>
            <option value="enterprise">Enterprise</option>
          </Select>
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="sector-max">Max domains</Label>
          <Input
            id="sector-max"
            type="number"
            min={1}
            max={500}
            className="w-32 font-mono"
            {...form.register("max_domains", { valueAsNumber: true })}
          />
          <FieldError id="sector-max-error" message={errors.max_domains?.message} />
        </div>
      </div>
      <Button type="submit" disabled={pending}>
        {pending ? "Launching…" : "Launch run"}
      </Button>
    </form>
  );
}
