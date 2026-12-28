// T9: the list screens render the specified columns and never touch contacts.
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LeadTable } from "@/components/leads/lead-table";
import { leadsHref, parseLeadsState } from "@/components/leads/url-state";
import { LaunchDrawer } from "@/components/runs/launch-drawer";
import { RunDetailView } from "@/components/runs/run-detail-view";
import { RunRow } from "@/components/runs/run-row";
import type { LeadCounts, RunListItem, RunRead } from "@/lib/api/schemas";
import { LEAD_ID, lead } from "./fixtures";
import { json, mockBff, renderWithClient } from "./harness";

const counts = { discovered: 0, enriching: 0, qualified: 0, disqualified: 0, indexed: 0, failed: 0 };

describe("T9 leads table", () => {
  it("has ten columns and opens a row without fetching contacts", async () => {
    const calls = mockBff(() => json({}));
    const open = vi.fn();
    renderWithClient(
      <LeadTable
        leads={[{ ...lead, qualification: { ...lead.qualification!, pain_points_detected: ["a", "b", "c", "d"] } }]}
        onOpen={open}
      />,
    );

    expect(screen.getAllByRole("columnheader")).toHaveLength(10);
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
    label: "Dental · Pune",
    seed_count: null,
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
    expect(body).toEqual({ mode: "seed", seed_domains: ["a.com", "b.com", "nope"] });
    expect(within(result).getByRole("link", { name: "View run" })).toHaveAttribute("href", `/runs/${LEAD_ID}`);
    expect(within(result).getByText("Rejected inputs (1)")).toBeInTheDocument();
  });

  it("shows the run limit and blocks a seed list over it", async () => {
    const calls = mockBff(() => json({}, 500));
    renderWithClient(<LaunchDrawer open onOpenChange={() => {}} />);

    expect(screen.getByText("Up to 10 domains per run.")).toBeInTheDocument();
    const many = Array.from({ length: 23 }, (_, i) => `d${i}.com`).join(" ");
    await userEvent.type(screen.getByLabelText("Seed domains"), `${many} https://www.D0.com/`);

    expect(screen.getByText("23 / 10")).toBeInTheDocument();
    expect(screen.getByText(/13 over the limit/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Launch run" })).toBeDisabled();
    expect(calls).toHaveLength(0);
  });

  it("explains a too-many-domains refusal from the API", async () => {
    mockBff(() =>
      json(
        { detail: "Too many domains: 21 after removing duplicates; the limit is 20 per run.", count: 21, limit: 20 },
        422,
      ),
    );
    renderWithClient(<LaunchDrawer open onOpenChange={() => {}} />);

    await userEvent.type(screen.getByLabelText("Seed domains"), "a.com");
    await userEvent.click(screen.getByRole("button", { name: "Launch run" }));

    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("Too many domains: 21 after removing duplicates"),
    );
  });

  it("tells a sector run how many companies it finds", async () => {
    renderWithClient(<LaunchDrawer open onOpenChange={() => {}} />);

    await userEvent.click(screen.getByRole("button", { name: "Sector discovery" }));

    expect(screen.getByText(/Finds up to 10 new companies per run/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Max domains")).not.toBeInTheDocument();
  });

  it("launches a sector run without a company size", async () => {
    let body: unknown;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init: RequestInit) => {
        body = JSON.parse(String(init.body));
        return json({ run_id: LEAD_ID, status: "PENDING", accepted_count: 0, rejected_inputs: [] }, 202);
      }),
    );
    renderWithClient(<LaunchDrawer open onOpenChange={() => {}} />);

    await userEvent.click(screen.getByRole("button", { name: "Sector discovery" }));
    expect(screen.queryByLabelText(/size/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Sector"), "Bearings");
    await userEvent.type(screen.getByLabelText("Region"), "Ohio");
    await userEvent.click(screen.getByRole("button", { name: "Launch run" }));

    await screen.findByRole("status");
    expect(body).toEqual({ mode: "sector", sector: "Bearings", region: "Ohio", keywords: [] });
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

describe("B1 run detail polling", () => {
  afterEach(() => vi.useRealTimers());

  const completed: RunRead["run"] = {
    id: LEAD_ID,
    status: "COMPLETED",
    input_params: { mode: "seed", seed_domains: ["acme.com"] },
    error: null,
    created_at: lead.created_at,
    updated_at: lead.created_at,
    started_at: lead.created_at,
    finished_at: lead.created_at,
  };

  async function openRun(leadCounts: LeadCounts) {
    vi.useFakeTimers();
    const calls = mockBff(() => json({ run: completed, lead_counts: leadCounts }));
    renderWithClient(<RunDetailView runId={LEAD_ID} />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByText("View leads from this run")).toBeInTheDocument();
    expect(calls).toHaveLength(1);
    return calls;
  }

  it("keeps polling a completed run while a lead is still being processed", async () => {
    const calls = await openRun({ ...counts, enriching: 1 });

    await act(() => vi.advanceTimersByTimeAsync(3_000));

    expect(calls.length).toBeGreaterThanOrEqual(2);
  });

  it("stops polling a completed run once every lead is terminal", async () => {
    const calls = await openRun({ ...counts, indexed: 1, disqualified: 1, failed: 1 });

    await act(() => vi.advanceTimersByTimeAsync(3_000));
    await act(() => vi.advanceTimersByTimeAsync(60_000));

    expect(calls).toHaveLength(1);
  });
});
