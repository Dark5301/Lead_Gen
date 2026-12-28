// LG-020: "Research again", its counter, and what the research found.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LeadDossier } from "@/components/dossier/lead-dossier";
import { LeadTable } from "@/components/leads/lead-table";
import { ResearchCounter } from "@/components/shell/research-counter";
import type { LeadDetail, LeadResearch, ResearchAgainQueue, SystemStatus } from "@/lib/api/schemas";
import { creditsLeftText } from "@/lib/research";
import { RESEARCH_PIECES, researchErrorLabel, type ResearchPiece } from "@/lib/status";
import { EMPTY_WEBSITE, LEAD_ID, SCRIPT, contacts, lead, systemStatus } from "./fixtures";
import { json, mockBff, renderWithClient } from "./harness";

vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), warning: vi.fn() }),
}));

const RESETS = "2026-12-29T00:00:00Z";
const EMPTY: ResearchAgainQueue = { limit: 10, max_credits: 12, credits_short: false, items: [] };

const item = (n: number, status: "WAITING" | "RUNNING") => ({
  id: `11111111-1111-4111-8111-${String(n).padStart(12, "0")}`,
  domain: `company${n}.com`,
  research_status: status,
});

function withCredits(used: number, cap: number | null): SystemStatus {
  const base = systemStatus(true);
  return {
    ...base,
    meta: {
      ...base.meta!,
      budgets: [{ meter: "tavily", used, cap, halted: false, resets_at: RESETS }],
      balances: [{ service: "tavily", known: true, credits_left: 812 }],
    },
  };
}

function open(
  changes: Partial<LeadDetail> = {},
  { queue = EMPTY as ResearchAgainQueue | null, answer = () => json({}, 404) as Response } = {},
) {
  const calls = mockBff((call) => {
    if (call.method === "POST") return answer();
    if (call.url.endsWith("/detail")) return json({ ...lead, ...changes });
    if (call.url.endsWith("/research-again")) return queue ? json(queue) : json({ detail: "x" }, 502);
    if (call.url.endsWith("/system")) return json(withCredits(62, 150));
    return json({ ...contacts, items: [], website: EMPTY_WEBSITE });
  });
  renderWithClient(<LeadDossier leadId={LEAD_ID} />);
  return calls;
}

const button = () => screen.findByRole("button", { name: "Research again" });

beforeEach(() => vi.clearAllMocks());

describe("the button", () => {
  it.each(["QUALIFIED", "INDEXED", "DISQUALIFIED", "FAILED"] as const)("is offered for a %s lead", async (status) => {
    open({ status });

    await waitFor(async () => expect(await button()).toBeEnabled());
  });

  it("asks first, with the most it can cost and what is left today", async () => {
    const calls = open({}, { answer: () => json({ lead_id: LEAD_ID, research_status: "WAITING" }, 202) });
    await waitFor(async () => expect(await button()).toBeEnabled());

    await userEvent.click(await button());
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("This can cost up to 12 credits. 88 credits are left today.");
    expect(dialog).toHaveTextContent("The current result stays until the new one is ready.");
    expect(calls.filter((call) => call.method === "POST")).toHaveLength(0);

    await userEvent.click(within(dialog).getByRole("button", { name: "Research again" }));

    await waitFor(() =>
      expect(calls.filter((call) => call.method === "POST").map((call) => call.url)).toEqual([
        `/api/bff/leads/${LEAD_ID}/research-again`,
      ]),
    );
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("says that it will wait when too few credits are left", async () => {
    open({}, { queue: { ...EMPTY, credits_short: true } });
    await waitFor(async () => expect(await button()).toBeEnabled());

    await userEvent.click(await button());

    expect(await screen.findByRole("alertdialog")).toHaveTextContent(
      "That is not enough, so it waits for the daily reset.",
    );
  });

  it.each<[string, Partial<LeadDetail>, ResearchAgainQueue | null, string]>([
    ["the first research", { status: "ENRICHING" }, EMPTY, "The first research of this company is not finished."],
    [
      "a contact search",
      { contacts_status: "SEARCHING" },
      EMPTY,
      "A contact search is in progress. Try again when it is finished.",
    ],
    [
      "a full queue",
      {},
      { ...EMPTY, items: Array.from({ length: 10 }, (_, n) => item(n, "RUNNING")) },
      "10 companies are already being researched again, which is the most at one time. Wait until one is finished.",
    ],
    ["an unknown queue", {}, null, "The research queue cannot be read right now."],
  ])("is off during %s, and says why", async (_case, changes, queue, reason) => {
    open(changes, { queue });

    expect(await screen.findByText(reason)).toBeInTheDocument();
    expect(await button()).toBeDisabled();
  });

  it("explains a refusal in words", async () => {
    open({}, { answer: () => json({ detail: "research again limit reached" }, 409) });
    await waitFor(async () => expect(await button()).toBeEnabled());

    await userEvent.click(await button());
    await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Research again" }));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Too many companies are being researched again. Wait until one is finished.",
      ),
    );
  });
});

describe("a lead that is being researched again", () => {
  it.each<["WAITING" | "RUNNING", boolean, RegExp]>([
    ["RUNNING", false, /^Researching again\. Until/],
    ["WAITING", false, /^Researching again: waiting to start\./],
    ["WAITING", true, /^Researching again: waiting for credits\. It starts by itself after the daily reset\./],
  ])("%s, credits short: %s", async (status, short, text) => {
    open({ research_status: status }, { queue: { ...EMPTY, credits_short: short, items: [item(1, status)] } });

    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Research again" })).not.toBeInTheDocument();
    // The old result stays on the page.
    expect(screen.getByText("Pain points")).toBeInTheDocument();
  });

  it("says why the last attempt gave nothing, and offers another", async () => {
    open({ research_status: "FAILED", research_error_type: "SiteRefused" });

    expect(
      await screen.findByText(/did not work: site refused, check by hand\. The result on this page is unchanged\./),
    ).toBeInTheDocument();
    await waitFor(async () => expect(await button()).toBeEnabled());
  });

  it("never shows an unknown error as a code", () => {
    expect(researchErrorLabel("RemoteProtocolError")).toBe("a technical problem");
    expect(researchErrorLabel(null)).toBe("a technical problem");
    expect(researchErrorLabel("NoEvidence")).toBe("no usable pages found");
  });
});

const fact = (claim: string, more: Partial<LeadResearch["pieces"][number]["facts"][number]> = {}) => ({
  claim,
  quote: `quote for ${claim}`,
  url: "https://www.epicor.com/acme",
  own_site: false,
  date: null,
  estimate: false,
  old: false,
  ...more,
});

function research(changes: Partial<LeadResearch> = {}): LeadResearch {
  const found: Partial<Record<ResearchPiece, Pick<LeadResearch["pieces"][number], "state" | "facts">>> = {
    quoting_ordering: { state: "found_own_site", facts: [fact("Quotes by email", { url: "https://acme.com/quote" })] },
    software: { state: "found_outside", facts: [fact("Runs Prophet 21", { date: "2021-03", old: true })] },
    staff_locations: {
      state: "conflicting",
      facts: [fact("About 40 people", { estimate: true }), fact(`90 people ${SCRIPT}`, { url: "javascript:alert(1)" })],
    },
    hiring: { state: "not_found", facts: [fact("Maybe a sales job")] },
  };
  return {
    created_at: "2026-12-28T10:00:00Z",
    trigger: "run",
    mode: "agent",
    pieces: RESEARCH_PIECES.map((piece) => ({ piece, state: "not_found" as const, facts: [], ...found[piece] })),
    credits_used: 9,
    cut_short: false,
    status_before: "DISQUALIFIED",
    score_before: 5,
    status_after: "QUALIFIED",
    score_after: 8,
    ...changes,
  };
}

describe("what the research found", () => {
  it("shows the seven pieces in words, with facts, sources and dates", async () => {
    open({ research: research() });

    const card = await screen.findByLabelText("Research");
    const pieces = within(card).getAllByRole("heading", { level: 3 });
    expect(pieces).toHaveLength(7);
    const text = card.textContent ?? "";
    expect(text).toContain("9 credits used");
    expect(text).toContain("How it handles quotes and ordersFound on its own siteQuotes by email");
    expect(text).toContain("Software it usesFound on another siteRuns Prophet 21");
    expect(text).toContain("Page dated 2021-03Old");
    expect(text).toContain("Staff and locationsSources disagreeAbout 40 people");
    expect(text).toContain("No date on the pageEstimate");
    expect(text).toContain("Who it is hiringNot foundThese pages give a hint, but do not settle it:");
    expect(text).not.toMatch(/found_|not_found|quoting_ordering|signs_of_change/);
    expect(within(card).getByRole("link", { name: "acme.com" })).toHaveAttribute("href", "https://acme.com/quote");
    expect(within(card).getByText(`90 people ${SCRIPT}`)).toBeInTheDocument();
    expect(document.querySelector('a[href^="javascript:"], script')).toBeNull();
  });

  it("shows both sides of a conflict", async () => {
    open({ research: research() });

    const card = await screen.findByLabelText("Research");
    expect(within(card).getByText("About 40 people")).toBeInTheDocument();
    expect(within(card).getByText(/^90 people/)).toBeInTheDocument();
  });

  it("says when it was cut short", async () => {
    open({ research: research({ cut_short: true }) });

    expect(
      await screen.findByText("This research was cut short. You can research this company again."),
    ).toBeInTheDocument();
  });

  it("puts the old and the new result side by side after researching again", async () => {
    open({ status: "INDEXED", research: research({ trigger: "again" }) });

    const both = await screen.findByLabelText("Result before and after");
    expect(both).toHaveTextContent("BeforeDisqualified5After researching againIndexed8");
  });

  it("compares nothing after the first research, and shows no card without one", async () => {
    open({ research: research() });
    await screen.findByLabelText("Research");
    expect(screen.queryByLabelText("Result before and after")).not.toBeInTheDocument();
  });

  it("works without the agent, too", async () => {
    open({ research: research({ trigger: "again", mode: "pages", pieces: [], credits_used: null }) });

    expect(await screen.findByLabelText("Result before and after")).toBeInTheDocument();
    expect(screen.queryByText("Not found")).not.toBeInTheDocument();
  });
});

describe("a site that refuses us", () => {
  it("is named on the lead page and in the list", async () => {
    open({ status: "FAILED", failure_kind: "site_refused" });
    expect(await screen.findByText("Site refused, check by hand.")).toBeInTheDocument();

    const { research: _research, ...row } = { ...lead, status: "FAILED" as const, failure_kind: "site_refused" as const };
    void _research;
    renderWithClient(<LeadTable leads={[row]} onOpen={() => {}} />);
    expect(screen.getByText("Site refused, check by hand")).toBeInTheDocument();
  });
});

describe("the counter in the top bar", () => {
  it("is hidden while nothing is researched again", async () => {
    const calls = mockBff(() => json(EMPTY));
    const { container } = renderWithClient(<ResearchCounter />);

    await waitFor(() => expect(calls).toHaveLength(1));
    expect(container).toBeEmptyDOMElement();
  });

  it("counts, and lists the leads with links", async () => {
    const items = [item(1, "RUNNING"), item(2, "RUNNING"), item(3, "RUNNING"), item(4, "WAITING"), item(5, "WAITING")];
    mockBff(() => json({ ...EMPTY, credits_short: true, items }));
    renderWithClient(<ResearchCounter />);

    await userEvent.click(
      await screen.findByRole("button", { name: "Researching again: 3 running, 2 waiting for credits" }),
    );

    expect(await screen.findByRole("link", { name: "company4.com" })).toHaveAttribute("href", `/leads/${items[3]!.id}`);
    expect(screen.getAllByRole("link")).toHaveLength(5);
    expect(screen.getAllByText("Waiting for credits")).toHaveLength(2);
  });

  it("does not blame the credits when there are enough", async () => {
    mockBff(() => json({ ...EMPTY, items: [item(1, "WAITING")] }));
    renderWithClient(<ResearchCounter />);

    expect(await screen.findByRole("button", { name: "Researching again: 1 waiting" })).toBeInTheDocument();
  });
});

describe("the credits left", () => {
  it.each<[number, number | null, string]>([
    [62, 150, "88 credits are left today."],
    [149, 150, "1 credit is left today."],
    [200, 150, "0 credits are left today."],
    [62, null, "There is no daily limit; 812 credits are left this month."],
  ])("%i of %s used", (used, cap, text) => {
    expect(creditsLeftText(withCredits(used, cap).meta)).toBe(text);
  });

  it("admits when it does not know", () => {
    expect(creditsLeftText(null)).toBe("How many credits are left today is not known.");
  });
});
