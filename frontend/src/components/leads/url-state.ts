import { isUuid } from "@/lib/format";
import { CONTACT_STATUSES, LEAD_STATUSES, type ContactStatus, type LeadStatus } from "@/lib/status";

export interface LeadsUrlState {
  readonly mode: "browse" | "search";
  readonly status: LeadStatus | null;
  readonly minScore: number | null;
  readonly contactsStatus: ContactStatus | null;
  readonly runId: string | null;
  readonly q: string;
  readonly lead: string | null;
}

function oneOf<T extends string>(values: readonly T[], value: string | null): T | null {
  return values.find((candidate) => candidate === value) ?? null;
}

function uuidOrNull(value: string | null): string | null {
  return value !== null && isUuid(value) ? value : null;
}

/** Anything that does not validate is ignored, so a hand-edited URL is safe. */
export function parseLeadsState(params: Pick<URLSearchParams, "get">): LeadsUrlState {
  const score = Number(params.get("min_score"));
  return {
    mode: params.get("mode") === "search" ? "search" : "browse",
    status: oneOf(LEAD_STATUSES, params.get("status")),
    minScore: Number.isInteger(score) && score >= 1 && score <= 10 ? score : null,
    contactsStatus: oneOf(CONTACT_STATUSES, params.get("contacts_status")),
    runId: uuidOrNull(params.get("run_id")),
    q: (params.get("q") ?? "").slice(0, 500),
    lead: uuidOrNull(params.get("lead")),
  };
}

export function leadsHref(state: LeadsUrlState): `/leads${string}` {
  const query = new URLSearchParams();
  if (state.mode === "search") query.set("mode", "search");
  if (state.status) query.set("status", state.status);
  if (state.minScore !== null) query.set("min_score", String(state.minScore));
  if (state.contactsStatus) query.set("contacts_status", state.contactsStatus);
  if (state.runId) query.set("run_id", state.runId);
  if (state.q) query.set("q", state.q);
  if (state.lead) query.set("lead", state.lead);
  const text = query.toString();
  return text ? `/leads?${text}` : "/leads";
}
