import { describe, expect, it } from "vitest";
import { domainHref, linkedInHref, processedPercent, telHref } from "@/lib/format";
import {
  CONTACT_TOKENS,
  LEAD_TOKENS,
  RUN_TOKENS,
  VERIFICATION_TOKENS,
  errorTypeLabel,
  isActiveLead,
  LEAD_STATUSES,
  scoreToken,
} from "@/lib/status";

describe("status tokens", () => {
  it("uses the specified lead colours", () => {
    expect(Object.fromEntries(Object.entries(LEAD_TOKENS).map(([k, v]) => [k, v.dot]))).toEqual({
      DISCOVERED: "bg-slate-400",
      ENRICHING: "bg-sky-400",
      QUALIFIED: "bg-emerald-400",
      DISQUALIFIED: "bg-zinc-500",
      INDEXED: "bg-violet-400",
      FAILED: "bg-rose-400",
    });
    expect(LEAD_TOKENS.ENRICHING.pulse).toBe(true);
    expect(RUN_TOKENS.RUNNING.pulse).toBe(true);
    expect(CONTACT_TOKENS.SEARCHING.pulse).toBe(true);
    expect(CONTACT_TOKENS.PENDING.dot).toBe("bg-amber-400");
    expect(VERIFICATION_TOKENS.unverified.badge).toContain("border-dashed");
  });

  it.each([
    [1, "rose"],
    [4, "rose"],
    [5, "amber"],
    [6, "amber"],
    [7, "emerald"],
    [8, "emerald"],
    [9, "bg-emerald-500"],
    [10, "ring-2"],
  ])("colours score %i", (score, expected) => {
    expect(scoreToken(score).badge).toContain(expected);
  });

  it("shows a dash for no score", () => {
    expect(scoreToken(null).label).toBe("—");
  });
});

describe("format", () => {
  it("builds links only from well-formed values", () => {
    expect(domainHref("acme.com")).toBe("https://acme.com");
    expect(domainHref("acme.com/@evil.com")).toBeNull();
    expect(linkedInHref("https://uk.linkedin.com/in/jane-doe")).not.toBeNull();
    expect(linkedInHref("javascript:alert(1)")).toBeNull();
    expect(linkedInHref("https://linkedin.com.evil.com/in/jane")).toBeNull();
    expect(telHref("+14155550100")).toBe("tel:+14155550100");
    expect(telHref("+1 (415) 555")).toBeNull();
  });

  it("computes the processed share", () => {
    const counts = { discovered: 1, enriching: 1, qualified: 1, disqualified: 0, indexed: 0, failed: 0 };

    expect(processedPercent(counts)).toBe(33);
    expect(processedPercent({ ...counts, discovered: 0, enriching: 0, qualified: 0 })).toBe(0);
  });
});

describe("errorTypeLabel", () => {
  it.each([
    ["DomainRedirected", "Redirects to another domain"],
    ["ParkedDomain", "Parked or for-sale domain"],
    ["DomainUnresolvable", "Domain does not resolve"],
    ["UnsafeAddress", "Non-public address"],
    ["SiteUnreachable", "Site could not be reached"],
    ["NoEvidence", "No usable pages found"],
  ])("labels %s", (type, label) => {
    expect(errorTypeLabel(type)).toBe(label);
  });

  it("leaves other types as they are", () => {
    expect(errorTypeLabel("UpstreamError")).toBe("UpstreamError");
    expect(errorTypeLabel("ComplianceExcluded")).toBe("ComplianceExcluded");
  });
});

describe("isActiveLead", () => {
  it("is true only while a lead is being processed", () => {
    expect(LEAD_STATUSES.filter(isActiveLead)).toEqual(["DISCOVERED", "ENRICHING"]);
  });
});
