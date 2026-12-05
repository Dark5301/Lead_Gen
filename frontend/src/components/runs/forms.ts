import { z } from "zod";
import { MAX_SEEDS, parseSeeds } from "@/lib/seed-parse";

export const DEFAULT_MAX_DOMAINS = 50;

const maxDomains = z
  .number({ error: "Enter a number from 1 to 500" })
  .int("Use a whole number")
  .min(1, "At least 1")
  .max(500, "At most 500");

export const seedFormSchema = z.object({
  seeds: z.string().superRefine((value, context) => {
    const parsed = parseSeeds(value);
    const fail = (message: string) => context.addIssue({ code: "custom", message });
    if (parsed.tooLong > 0) fail(`${parsed.tooLong} entries are longer than 2048 characters`);
    else if (parsed.entries.length === 0) fail("Add at least one domain");
    else if (parsed.overLimit) fail(`At most ${MAX_SEEDS} unique domains per run`);
  }),
  max_domains: maxDomains,
});

export const sectorFormSchema = z.object({
  sector: z.string().trim().min(2, "At least 2 characters").max(100, "At most 100 characters"),
  region: z.string().trim().min(2, "At least 2 characters").max(100, "At most 100 characters"),
  keywords: z.array(z.string().min(2).max(50)).max(10),
  company_size: z.enum(["", "smb", "mid_market", "enterprise"]),
  max_domains: maxDomains,
});

export type SeedFormValues = z.infer<typeof seedFormSchema>;
export type SectorFormValues = z.infer<typeof sectorFormSchema>;
