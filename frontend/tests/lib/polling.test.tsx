// LG-014 V14-1 to V14-7: which queries poll, how often, and what they keep.

import { QueryClient, QueryClientProvider, type Query } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient, DEFAULT_STALE_MS } from "@/app/providers";
import {
  queryKeys,
  useContacts,
  useCreateRun,
  useLeadDetail,
  useLeads,
  useResearchAgainQueue,
  type LeadFilters,
} from "@/lib/api/queries";
import type { LeadDetail } from "@/lib/api/schemas";
import type { ContactStatus, LeadStatus, ResearchStatus } from "@/lib/status";
import { contacts, lead, LEAD_ID } from "../components/fixtures";
import { json, mockBff } from "../components/harness";

const FILTERS: LeadFilters = { status: null, minScore: null, contactsStatus: null, runId: null };

function row(status: LeadStatus, contactsStatus: ContactStatus = "NOT_REQUESTED") {
  const { attempt_count, prompt_version, model_name, error_logs, ...read } = lead;
  void [attempt_count, prompt_version, model_name, error_logs];
  return { ...read, status, contacts_status: contactsStatus };
}

const page = (...items: ReturnType<typeof row>[]) => json({ items, next_cursor: null });

function detail(status: LeadStatus): Response {
  const body: LeadDetail = { ...lead, status };
  return json(body);
}

function wrapperFor(client: QueryClient) {
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

function renderLeads() {
  return renderHook(() => useLeads(FILTERS, null, true), {
    wrapper: wrapperFor(createQueryClient()),
  });
}

function renderDetail() {
  return renderHook(() => useLeadDetail(LEAD_ID), { wrapper: wrapperFor(createQueryClient()) });
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("useLeads polling", () => {
  it("polls every 5 s while a row is being processed, then stops", async () => {
    let finished = false;
    const calls = mockBff(() =>
      finished
        ? page(row("INDEXED", "FOUND"), row("DISQUALIFIED"), row("FAILED", "NONE_FOUND"))
        : page(row("ENRICHING")),
    );
    const view = renderLeads();
    await advance(0);
    expect(calls).toHaveLength(1);

    finished = true;
    await advance(4_999);
    expect(calls).toHaveLength(1);
    await advance(1);
    expect(calls).toHaveLength(2);
    await advance(10); // React Query notifies observers on a timer
    expect(view.result.current.data?.items).toHaveLength(3);

    await advance(60_000);
    expect(calls).toHaveLength(2);
  });

  it("polls every 15 s while only contacts are being searched", async () => {
    const calls = mockBff(() => page(row("INDEXED", "SEARCHING")));
    renderLeads();
    await advance(0);

    await advance(5_000);
    expect(calls).toHaveLength(1);
    await advance(10_000);
    expect(calls).toHaveLength(2);
  });

  it("does not poll when every row is settled", async () => {
    const calls = mockBff(() =>
      page(row("QUALIFIED"), row("INDEXED", "FOUND"), row("DISQUALIFIED"), row("FAILED", "FAILED")),
    );
    renderLeads();

    await advance(60_000);

    expect(calls).toHaveLength(1);
  });
});

describe("useLeadDetail polling", () => {
  it("polls every 3 s while the lead is being processed, then stops", async () => {
    let finished = false;
    const calls = mockBff(() => detail(finished ? "INDEXED" : "DISCOVERED"));
    renderDetail();
    await advance(0);
    expect(calls).toHaveLength(1);

    finished = true;
    await advance(3_000);
    expect(calls).toHaveLength(2);

    await advance(60_000);
    expect(calls).toHaveLength(2);
  });

  it("does not poll a qualified lead", async () => {
    const calls = mockBff(() => detail("QUALIFIED"));
    renderDetail();

    await advance(60_000);

    expect(calls).toHaveLength(1);
  });
});

describe("polling while a lead is researched again", () => {
  const again = (research_status: ResearchStatus) => json({ ...lead, research_status } satisfies LeadDetail);

  it.each<[ResearchStatus, number]>([
    ["RUNNING", 5_000],
    ["WAITING", 15_000],
  ])("asks for a %s lead every %i ms, until it is done", async (status, interval) => {
    let finished = false;
    const calls = mockBff(() => again(finished ? "IDLE" : status));
    renderDetail();
    await advance(0);

    await advance(interval - 1);
    expect(calls).toHaveLength(1);
    finished = true;
    await advance(1);
    expect(calls).toHaveLength(2);
    await advance(60_000);
    expect(calls).toHaveLength(2);
  });

  it("asks for the queue every 5 s while it holds a lead, else every 30 s", async () => {
    const item = { id: LEAD_ID, domain: "acme.com", research_status: "RUNNING" as const };
    let items = [item];
    const calls = mockBff(() => json({ limit: 10, max_credits: 12, credits_short: false, items }));
    renderHook(() => useResearchAgainQueue(), { wrapper: wrapperFor(createQueryClient()) });
    await advance(0);

    items = [];
    await advance(5_000);
    expect(calls).toHaveLength(2);
    await advance(10); // React Query notifies observers on a timer
    await advance(29_000);
    expect(calls).toHaveLength(2);
    await advance(1_000);
    expect(calls).toHaveLength(3);
  });
});

describe("query client defaults", () => {
  it("keeps ordinary data fresh for 30 s and contacts not at all", async () => {
    mockBff(() => json(contacts));
    const client = createQueryClient();
    expect(DEFAULT_STALE_MS).toBe(30_000);
    expect(client.getDefaultOptions().queries?.staleTime).toBe(30_000);

    renderHook(() => useContacts(LEAD_ID), { wrapper: wrapperFor(client) });
    await advance(0);

    const query = client.getQueryCache().find({ queryKey: queryKeys.contacts(LEAD_ID) }) as Query;
    expect(query.observers[0]?.options).toMatchObject({
      staleTime: 0,
      gcTime: 0,
      retry: false,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
    });
  });

  it("refreshes runs and leads after a run is created", async () => {
    mockBff(() =>
      json(
        {
          run_id: "33333333-3333-4333-8333-333333333333",
          status: "PENDING",
          accepted_count: 1,
          rejected_inputs: [],
        },
        202,
      ),
    );
    const client = createQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useCreateRun(), { wrapper: wrapperFor(client) });

    await act(async () => {
      await result.current.mutateAsync({ mode: "seed", seed_domains: ["acme.com"] });
    });

    expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([["runs"], ["leads"]]);
  });
});
