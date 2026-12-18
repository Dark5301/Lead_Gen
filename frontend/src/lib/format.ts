import type { LeadCounts } from "@/lib/api/schemas";

/** The pipeline stages, in bar order. */
export const COUNT_STAGES = [
  ["discovered", "DISCOVERED"],
  ["enriching", "ENRICHING"],
  ["qualified", "QUALIFIED"],
  ["disqualified", "DISQUALIFIED"],
  ["indexed", "INDEXED"],
  ["failed", "FAILED"],
] as const;

export function totalLeads(counts: LeadCounts): number {
  return COUNT_STAGES.reduce((sum, [key]) => sum + counts[key], 0);
}

/** Share of leads that have left discovery and enrichment, rounded down. */
export function processedPercent(counts: LeadCounts): number {
  const total = totalLeads(counts);
  if (total === 0) return 0;
  const done = counts.qualified + counts.disqualified + counts.indexed + counts.failed;
  return Math.floor((done / total) * 100);
}

const dateTime = new Intl.DateTimeFormat("en-GB", {
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
});

export function formatDateTime(value: string | null): string {
  if (value === null) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : dateTime.format(date);
}

const DOMAIN_PATTERN = /^([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$/;
const LINKEDIN_PATTERN = /^https:\/\/([a-z]{2,3}\.)?linkedin\.com\/in\/[A-Za-z0-9_%-]{3,100}\/?$/;
const E164_PATTERN = /^\+[1-9][0-9]{6,14}$/;

/** An external link is built only from a value that still looks like what it claims. */
export function domainHref(domain: string): string | null {
  return DOMAIN_PATTERN.test(domain) ? `https://${domain}` : null;
}

export function linkedInHref(url: string | null): string | null {
  return url !== null && LINKEDIN_PATTERN.test(url) ? url : null;
}

export function telHref(phone: string | null): string | null {
  return phone !== null && E164_PATTERN.test(phone) ? `tel:${phone}` : null;
}

/** The hostname of an http(s) URL, or null for anything else (javascript:, data:, garbage). */
export function safeSource(url: string | null): { href: string; host: string } | null {
  if (url === null) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return { href: parsed.href, host: parsed.host };
  } catch {
    return null;
  }
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isUuid(value: string): boolean {
  return UUID_PATTERN.test(value);
}
