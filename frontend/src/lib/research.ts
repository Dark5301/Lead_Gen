/** Words for the research of a company (LG-020). The console never shows the codes. */
import type { ResearchAgainQueue, SystemMeta } from "@/lib/api/schemas";
import type { PieceState, ResearchPiece } from "@/lib/status";

export const PIECE_LABELS: Readonly<Record<ResearchPiece, string>> = {
  quoting_ordering: "How it handles quotes and orders",
  online_ordering: "Ordering online",
  software: "Software it uses",
  staff_locations: "Staff and locations",
  ownership: "Who owns it",
  hiring: "Who it is hiring",
  signs_of_change: "Signs of change",
};

export const PIECE_STATE_LABELS: Readonly<Record<PieceState, string>> = {
  found_own_site: "Found on its own site",
  found_outside: "Found on another site",
  conflicting: "Sources disagree",
  not_found: "Not found",
};

const number = new Intl.NumberFormat("en-GB", { maximumFractionDigits: 1 });
const dollars = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });

export function creditsText(credits: number): string {
  return `${number.format(credits)} ${credits === 1 ? "credit" : "credits"}`;
}

/** An estimate, so it is never shown as an exact figure. */
export function dollarsText(amount: number | null): string {
  if (amount === null) return "price not known";
  if (amount > 0 && amount < 0.01) return "under $0.01";
  return `about ${dollars.format(amount)}`;
}

/** What Tavily still allows, in one sentence, for the confirmation. */
export function creditsLeftText(meta: SystemMeta | null | undefined): string {
  const tavily = meta?.budgets?.find((budget) => budget.meter === "tavily");
  if (!tavily) return "How many credits are left today is not known.";
  if (tavily.halted) return "Tavily has stopped for today, so no credits are left.";
  if (tavily.cap !== null) {
    const left = Math.max(tavily.cap - tavily.used, 0);
    return `${creditsText(left)} ${left === 1 ? "is" : "are"} left today.`;
  }
  const month = meta?.balances.find((balance) => balance.service === "tavily");
  return month?.known && month.credits_left !== null
    ? `There is no daily limit; ${creditsText(month.credits_left)} are left this month.`
    : "There is no daily limit.";
}

/** "3 running, 2 waiting for credits", or null when nothing is in the queue. */
export function queueText(queue: ResearchAgainQueue): string | null {
  const running = queue.items.filter((item) => item.research_status === "RUNNING").length;
  const waiting = queue.items.length - running;
  const parts = [];
  if (running > 0) parts.push(`${running} running`);
  if (waiting > 0) parts.push(`${waiting} waiting${queue.credits_short ? " for credits" : ""}`);
  return parts.length > 0 ? parts.join(", ") : null;
}
