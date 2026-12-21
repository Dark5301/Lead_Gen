import type { LeadRead } from "@/lib/api/schemas";
import type { RejectionReason } from "@/lib/status";

/** Words for what prompt v5 found out about a company (LG-017). */

type Size = Pick<LeadRead, "size_label" | "stated_employees" | "stated_locations">;

const number = new Intl.NumberFormat("en-US");

function counted(value: number, singular: string): string {
  return `${number.format(value)} ${singular}${value === 1 ? "" : "s"}`;
}

/** The company's size in words, or null for a lead that was never asked about it. */
export function sizeText(lead: Size): string | null {
  if (lead.size_label === null) return null;
  const { stated_employees: employees, stated_locations: locations } = lead;
  const known =
    employees !== null
      ? counted(employees, "employee")
      : locations !== null
        ? counted(locations, "location")
        : null;
  if (known === null) return "Size unknown";
  switch (lead.size_label) {
    case "too_big":
      return `Too big: ${known}`;
    case "larger_than_ideal":
      return `Larger than ideal: ${known}`;
    case "unknown":
      return `${known}, headcount unknown`;
    default:
      return known;
  }
}

/** One line for the operator about why a lead was rejected. */
export function reasonText(reason: RejectionReason, lead: Size & Pick<LeadRead, "ai_readiness_score">): string {
  switch (reason) {
    case "manufacturer":
      return "Manufacturer: it mainly sells goods it makes itself";
    case "automation_vendor":
      return "Automation vendor: it sells automation itself";
    case "too_big":
      return sizeText({ ...lead, size_label: "too_big" }) ?? "Too big";
    case "no_manual_work":
      return "No manual work found that automation could take over";
    case "low_score":
      return lead.ai_readiness_score === null
        ? "Score too low"
        : `Score too low: ${lead.ai_readiness_score} out of 10`;
    case "few_own_quotes":
      return "Too little evidence on the company's own pages";
  }
}
