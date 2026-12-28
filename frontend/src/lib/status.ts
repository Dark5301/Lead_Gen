export const LEAD_STATUSES = [
  "DISCOVERED",
  "ENRICHING",
  "QUALIFIED",
  "DISQUALIFIED",
  "INDEXED",
  "FAILED",
] as const;
export const RUN_STATUSES = ["PENDING", "RUNNING", "COMPLETED", "FAILED"] as const;
export const CONTACT_STATUSES = [
  "NOT_REQUESTED",
  "PENDING",
  "SEARCHING",
  "FOUND",
  "NONE_FOUND",
  "FAILED",
] as const;
export const VERIFICATION_STATUSES = ["valid", "catch_all", "invalid", "unknown", "unverified"] as const;
export const MATURITIES = ["Legacy", "Modern", "AI-Native"] as const;
export const SENIORITIES = ["OWNER", "FOUNDER", "C_LEVEL", "VP", "HEAD", "DIRECTOR"] as const;

// Prompt v5 (LG-017). The console never shows these codes, only words for them.
export const BUSINESS_TYPES = ["distributor", "manufacturer", "automation_vendor", "other", "unclear"] as const;
export const SIZE_LABELS = ["too_big", "larger_than_ideal", "in_range", "unknown"] as const;
export const REJECTION_REASONS = [
  "manufacturer",
  "automation_vendor",
  "too_big",
  "no_manual_work",
  "low_score",
  "few_own_quotes",
] as const;

// "Research again" and what the research agent found (LG-020). Codes, never shown.
export const RESEARCH_STATUSES = ["IDLE", "WAITING", "RUNNING", "FAILED"] as const;
export const RESEARCH_PIECES = [
  "quoting_ordering",
  "online_ordering",
  "software",
  "staff_locations",
  "ownership",
  "hiring",
  "signs_of_change",
] as const;
export const PIECE_STATES = ["found_own_site", "found_outside", "conflicting", "not_found"] as const;

export type ResearchStatus = (typeof RESEARCH_STATUSES)[number];
export type ResearchPiece = (typeof RESEARCH_PIECES)[number];
export type PieceState = (typeof PIECE_STATES)[number];
export type BusinessType = (typeof BUSINESS_TYPES)[number];
export type RejectionReason = (typeof REJECTION_REASONS)[number];
export type LeadStatus = (typeof LEAD_STATUSES)[number];
export type RunStatus = (typeof RUN_STATUSES)[number];
export type ContactStatus = (typeof CONTACT_STATUSES)[number];
export type VerificationStatus = (typeof VERIFICATION_STATUSES)[number];
export type Maturity = (typeof MATURITIES)[number];

export const BUSINESS_TYPE_LABELS: Readonly<Record<BusinessType, string>> = {
  distributor: "Distributor",
  manufacturer: "Manufacturer",
  automation_vendor: "Automation vendor",
  other: "Another kind of company",
  unclear: "Not clear from its pages",
};

export interface Token {
  readonly label: string;
  /** Solid colour, for dots and bar segments. */
  readonly dot: string;
  /** Tinted badge. */
  readonly badge: string;
  readonly pulse?: boolean;
}

const slate = {
  dot: "bg-slate-400",
  badge: "border-slate-400/40 bg-slate-400/10 text-slate-700 dark:text-slate-300",
};
const sky = {
  dot: "bg-sky-400",
  badge: "border-sky-400/40 bg-sky-400/10 text-sky-800 dark:text-sky-300",
};
const emerald = {
  dot: "bg-emerald-400",
  badge: "border-emerald-400/40 bg-emerald-400/10 text-emerald-800 dark:text-emerald-300",
};
const zinc = {
  dot: "bg-zinc-500",
  badge: "border-zinc-500/40 bg-zinc-500/10 text-zinc-700 dark:text-zinc-400",
};
const violet = {
  dot: "bg-violet-400",
  badge: "border-violet-400/40 bg-violet-400/10 text-violet-800 dark:text-violet-300",
};
const rose = {
  dot: "bg-rose-400",
  badge: "border-rose-400/40 bg-rose-400/10 text-rose-800 dark:text-rose-300",
};
const amber = {
  dot: "bg-amber-400",
  badge: "border-amber-400/40 bg-amber-400/10 text-amber-800 dark:text-amber-300",
};

export const LEAD_TOKENS: Readonly<Record<LeadStatus, Token>> = {
  DISCOVERED: { label: "Discovered", ...slate },
  ENRICHING: { label: "Enriching", ...sky, pulse: true },
  QUALIFIED: { label: "Qualified", ...emerald },
  DISQUALIFIED: { label: "Disqualified", ...zinc },
  INDEXED: { label: "Indexed", ...violet },
  FAILED: { label: "Failed", ...rose },
};

export const RUN_TOKENS: Readonly<Record<RunStatus, Token>> = {
  PENDING: { label: "Pending", ...slate },
  RUNNING: { label: "Running", ...sky, pulse: true },
  COMPLETED: { label: "Completed", ...emerald },
  FAILED: { label: "Failed", ...rose },
};

export const CONTACT_TOKENS: Readonly<Record<ContactStatus, Token>> = {
  NOT_REQUESTED: { label: "Not requested", ...zinc },
  PENDING: { label: "Pending", ...amber },
  SEARCHING: { label: "Searching", ...sky, pulse: true },
  FOUND: { label: "Found", ...emerald },
  NONE_FOUND: { label: "None found", ...zinc },
  FAILED: { label: "Failed", ...rose },
};

export const VERIFICATION_TOKENS: Readonly<Record<VerificationStatus, Token & { help: string }>> = {
  valid: { label: "Valid", help: "The mailbox was confirmed by the verifier.", ...emerald },
  catch_all: {
    label: "Catch-all",
    help: "The domain accepts every address, so this mailbox cannot be confirmed.",
    ...amber,
  },
  invalid: { label: "Invalid", help: "The verifier rejected this address.", ...rose },
  unknown: { label: "Unknown", help: "The verifier could not decide.", ...slate },
  unverified: {
    label: "Unverified",
    help: "No verification was run for this address.",
    dot: "bg-transparent",
    badge: "border-dashed border-zinc-400 text-zinc-600 dark:text-zinc-400",
  },
};

export const MATURITY_TOKENS: Readonly<Record<Maturity, Token>> = {
  Legacy: { label: "Legacy", ...amber },
  Modern: { label: "Modern", ...sky },
  "AI-Native": { label: "AI-Native", ...violet },
};

export function scoreToken(score: number | null): { readonly label: string; readonly badge: string } {
  if (score === null) return { label: "—", badge: "border-transparent text-muted-foreground" };
  const label = String(score);
  if (score <= 4) return { label, badge: rose.badge };
  if (score <= 6) return { label, badge: amber.badge };
  if (score <= 8) return { label, badge: emerald.badge };
  return { label, badge: "border-emerald-500 bg-emerald-500 text-emerald-950 ring-2 ring-emerald-400/50" };
}

export const isActiveRun = (status: RunStatus): boolean =>
  status === "PENDING" || status === "RUNNING";

export const isSearchingContacts = (status: ContactStatus): boolean =>
  status === "PENDING" || status === "SEARCHING";

export const isActiveLead = (status: LeadStatus): boolean =>
  status === "DISCOVERED" || status === "ENRICHING";

export const isResearchingAgain = (status: ResearchStatus): boolean =>
  status === "WAITING" || status === "RUNNING";

const ERROR_TYPE_LABELS: Readonly<Record<string, string>> = {
  DomainRedirected: "Redirects to another domain",
  ParkedDomain: "Parked or for-sale domain",
  DomainUnresolvable: "Domain does not resolve",
  UnsafeAddress: "Non-public address",
  SiteRefused: "Site refused, check by hand",
  SiteUnreachable: "Site could not be reached",
  NoEvidence: "No usable pages found",
};

/** Plain-language label for the error types that end a lead before scoring; others stay raw. */
export const errorTypeLabel = (errorType: string): string => ERROR_TYPE_LABELS[errorType] ?? errorType;

/** Why "Research again" gave no result. Unknown types are never shown as codes. */
export function researchErrorLabel(errorType: string | null): string {
  if (errorType === "ComplianceExcluded") return "the company is excluded";
  const known = errorType === null ? undefined : ERROR_TYPE_LABELS[errorType];
  return known === undefined ? "a technical problem" : known.charAt(0).toLowerCase() + known.slice(1);
}
