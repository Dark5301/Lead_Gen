import { z } from "zod";
import { RUN_DOMAIN_LIMIT } from "@/lib/run-limits";
import { MAX_SEEDS, parseSeeds } from "@/lib/seed-parse";

export const seedFormSchema = z.object({
  seeds: z.string().superRefine((value, context) => {
    const parsed = parseSeeds(value);
    const fail = (message: string) => context.addIssue({ code: "custom", message });
    if (parsed.tooLong > 0) fail(`${parsed.tooLong} entries are longer than 2048 characters`);
    else if (parsed.entries.length === 0) fail("Add at least one domain");
    else if (parsed.overLimit)
      fail(`${parsed.entries.length} domains; a run takes at most ${RUN_DOMAIN_LIMIT}. Remove some or split them into more runs.`);
    else if (parsed.entries.length + parsed.duplicates > MAX_SEEDS) fail(`At most ${MAX_SEEDS} entries`);
  }),
});

export const sectorFormSchema = z.object({
  sector: z.string().trim().min(2, "At least 2 characters").max(100, "At most 100 characters"),
  region: z.string().trim().min(2, "At least 2 characters").max(100, "At most 100 characters"),
  keywords: z.array(z.string().min(2).max(50)).max(10),
  company_size: z.enum(["", "smb", "mid_market", "enterprise"]),
});

export type SeedFormValues = z.infer<typeof seedFormSchema>;
export type SectorFormValues = z.infer<typeof sectorFormSchema>;
