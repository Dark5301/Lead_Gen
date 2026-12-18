import { RUN_DOMAIN_LIMIT } from "@/lib/run-limits";

/** The API refuses a request body with more raw entries than this. */
export const MAX_SEEDS = 500;
export const MAX_SEED_CHARS = 2048;
export const PREVIEW_CHIPS = 8;

export interface ParsedSeeds {
  /** Unique entries in first-seen order, as typed. */
  readonly entries: readonly string[];
  readonly duplicates: number;
  readonly tooLong: number;
  readonly overLimit: boolean;
  readonly preview: readonly string[];
  readonly hidden: number;
}

/**
 * Entries that name the same host are one: case, scheme, "www.", a port, a
 * path, a query or a trailing dot do not matter. The API counts the same way
 * when it applies the run limit (its count also leaves out invalid entries).
 */
function dedupeKey(entry: string): string {
  return entry
    .toLowerCase()
    .replace(/^https?:\/\//, "")
    .replace(/[/?#].*$/, "")
    .replace(/:\d+$/, "")
    .replace(/^www\./, "")
    .replace(/\.+$/, "");
}

export function parseSeeds(input: string): ParsedSeeds {
  const tokens = input.split(/[\s,]+/).filter(Boolean);
  const seen = new Set<string>();
  const entries: string[] = [];
  let duplicates = 0;
  let tooLong = 0;
  for (const token of tokens) {
    if (token.length > MAX_SEED_CHARS) {
      tooLong += 1;
      continue;
    }
    const key = dedupeKey(token);
    if (seen.has(key)) {
      duplicates += 1;
      continue;
    }
    seen.add(key);
    entries.push(token);
  }
  return {
    entries,
    duplicates,
    tooLong,
    overLimit: entries.length > RUN_DOMAIN_LIMIT,
    preview: entries.slice(0, PREVIEW_CHIPS),
    hidden: Math.max(0, entries.length - PREVIEW_CHIPS),
  };
}
