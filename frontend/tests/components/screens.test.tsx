// T9: the list screens render the specified columns and never touch contacts.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { LeadTable } from "@/components/leads/lead-table";
import { leadsHref, parseLeadsState } from "@/components/leads/url-state";
import { LaunchDrawer } from "@/components/runs/launch-drawer";
import { RunRow } from "@/components/runs/run-row";
import type { RunListItem } from "@/lib/api/schemas";
import { LEAD_ID, lead } from "./fixtures";
import { json, mockBff, renderWithClient } from "./harness";

const counts = { discovered: 0, enriching: 0, qualified: 0, disqualified: 0, indexed: 0, failed: 0 };

describe("T9 leads table", () => {
  it("has nine columns and opens a row without fetching contacts", async () => {
    const calls = mockBff(() => json({}));
    const open = vi.fn();
    renderWithClient(
      <LeadTable
        leads={[{ ...lead, qualification: { ...lead.qualification!, pain_points_detected: ["a", "b", "c", "d"] } }]}
        onOpen={open}
      />,
    );

    expect(screen.getAllByRole("columnheader")).toHaveLength(9);
    expect(screen.getByText("+2")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /acme\.com/ })).toHaveAttribute("href", "https://acme.com");
    await userEvent.click(screen.getByText("Acme"));
    expect(open).toHaveBeenCalledWith(LEAD_ID);
    expect(calls).toHaveLength(0);
  });

  it("ignores invalid URL state", () => {
    const state = parseLeadsState(new URLSearchParams("status=nope&min_score=99&run_id=x&lead=../a"));

    expect(state).toMatchObject({ status: null, minScore: null, runId: null, lead: null });
    expect(leadsHref(state)).toBe("/leads");
  });
});

describe("T9 runs", () => {
  const run: RunListItem = {
    id: LEAD_ID,
    status: "RUNNING",
    mode: "sector",
    max_domains: 50,
    label: "Dental · Pune",
    seed_count: null,
    company_size: null,
    error_type: null,
    created_at: lead.created_at,
    updated_at: lead.created_at,
    started_at: null,
    finished_at: null,
    lead_counts: counts,
  };

  it("shows an indeterminate bar for a sector run with no leads yet", () => {
    renderWithClient(
      <ul>
        <RunRow run={run} />
      </ul>,
    );

    expect(screen.getByRole("progressbar", { name: "Discovering domains" })).toBeInTheDocument();
  });

  it("launches a deduplicated seed run and reports rejected inputs", async () => {
    let body: unknown;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init: RequestInit) => {
        body = JSON.parse(String(init.body));
        return json({ run_id: LEAD_ID, status: "PENDING", accepted_count: 2, rejected_inputs: ["nope"] }, 202);
      }),
    );
    renderWithClient(<LaunchDrawer open onOpenChange={() => {}} />);

    await userEvent.type(screen.getByLabelText("Seed domains"), "a.com, b.com{Enter}A.com nope");
    await userEvent.click(screen.getByRole("button", { name: "Launch run" }));

    const result = await screen.findByRole("status");
    expect(body).toEqual({ mode: "seed", seed_domains: ["a.com", "b.com", "nope"], max_domains: 50 });
    expect(within(result).getByRole("link", { name: "View run" })).toHaveAttribute("href", `/runs/${LEAD_ID}`);
    expect(within(result).getByText("Rejected inputs (1)")).toBeInTheDocument();
  });

  it("shows the rejected list when no seed is valid", async () => {
    mockBff(() => json({ detail: "no valid seed domains", rejected_inputs: ["zzz"] }, 422));
    renderWithClient(<LaunchDrawer open onOpenChange={() => {}} />);

    await userEvent.type(screen.getByLabelText("Seed domains"), "zzz");
    await userEvent.click(screen.getByRole("button", { name: "Launch run" }));

    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("no valid seed domains"));
    expect(screen.getByText("Rejected inputs (1)")).toBeInTheDocument();
  });
});
