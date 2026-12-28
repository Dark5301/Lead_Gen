"use client";

import {
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useCallback, useState } from "react";
import {
  isActiveLead,
  isActiveRun,
  isResearchingAgain,
  isSearchingContacts,
  type ContactStatus,
  type LeadStatus,
  type RunStatus,
} from "@/lib/status";
import { apiDelete, apiFetch, withQuery } from "./client";
import {
  contactListSchema,
  contactRequestResponseSchema,
  leadDetailSchema,
  leadPageSchema,
  researchAgainQueueSchema,
  researchAgainResponseSchema,
  runCreateResponseSchema,
  runPageSchema,
  runReadSchema,
  systemStatusSchema,
  type ContactList,
  type LeadCounts,
  type RunInput,
} from "./schemas";

export const SYSTEM_POLL_MS = 15_000;
export const RUN_LIST_ACTIVE_MS = 5_000;
export const RUN_LIST_IDLE_MS = 30_000;
export const RUN_DETAIL_ACTIVE_MS = 3_000;
export const LEADS_ACTIVE_MS = 5_000;
// Contacts alone can wait on the daily budget for hours, so they poll slower.
export const LEADS_CONTACTS_MS = 15_000;
export const LEAD_DETAIL_ACTIVE_MS = 3_000;
export const CONTACT_POLL_MS = 5_000;
export const RESEARCH_RUNNING_MS = 5_000;
export const RESEARCH_QUEUE_ACTIVE_MS = 5_000;
export const RESEARCH_QUEUE_IDLE_MS = 30_000;
export const MAX_CONTACT_POLLS = 36;

// A run completes at the end of discovery, while its leads are still being
// processed. `qualified` is left out: a lead can stay there after indexing errors.
const inFlight = (s: RunStatus, c: LeadCounts) => isActiveRun(s) || c.discovered + c.enriching > 0;

export interface LeadFilters {
  readonly status: LeadStatus | null;
  readonly minScore: number | null;
  readonly contactsStatus: ContactStatus | null;
  readonly runId: string | null;
}

export interface SearchInput {
  readonly q: string;
  readonly minScore: number | null;
  readonly limit: number;
}

export const queryKeys = {
  system: ["system"] as const,
  runs: ["runs"] as const,
  run: (runId: string) => ["run", runId] as const,
  leads: ["leads"] as const,
  lead: (leadId: string) => ["lead", leadId] as const,
  researchAgain: ["research-again"] as const,
  contacts: (leadId: string) => ["contacts", leadId] as const,
};

export function useSystem() {
  return useQuery({
    queryKey: queryKeys.system,
    queryFn: ({ signal }) => apiFetch("/api/bff/system", systemStatusSchema, { signal }),
    refetchInterval: SYSTEM_POLL_MS,
    retry: false,
  });
}

export function useRuns(status: RunStatus | null) {
  return useInfiniteQuery({
    queryKey: [...queryKeys.runs, status],
    queryFn: ({ pageParam, signal }) =>
      apiFetch(withQuery("/api/bff/runs", { status, cursor: pageParam, limit: 25 }), runPageSchema, {
        signal,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    placeholderData: keepPreviousData,
    refetchInterval: (query) =>
      query.state.data?.pages.some((p) => p.items.some((r) => inFlight(r.status, r.lead_counts)))
        ? RUN_LIST_ACTIVE_MS
        : RUN_LIST_IDLE_MS,
  });
}

export function useRun(runId: string) {
  return useQuery({
    queryKey: queryKeys.run(runId),
    queryFn: ({ signal }) => apiFetch(`/api/bff/runs/${runId}`, runReadSchema, { signal }),
    refetchInterval: (query) =>
      query.state.data && inFlight(query.state.data.run.status, query.state.data.lead_counts)
        ? RUN_DETAIL_ACTIVE_MS
        : false,
  });
}

export function useCreateRun() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: RunInput) =>
      apiFetch("/api/bff/runs", runCreateResponseSchema, { method: "POST", json: input }),
    onSuccess: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: queryKeys.runs }),
        client.invalidateQueries({ queryKey: queryKeys.leads }),
      ]),
  });
}

export function useLeads(filters: LeadFilters, cursor: string | null, enabled: boolean) {
  return useQuery({
    queryKey: [...queryKeys.leads, "browse", filters, cursor],
    queryFn: ({ signal }) =>
      apiFetch(
        withQuery("/api/bff/leads", {
          status: filters.status,
          min_score: filters.minScore,
          contacts_status: filters.contactsStatus,
          run_id: filters.runId,
          cursor,
          limit: 25,
        }),
        leadPageSchema,
        { signal },
      ),
    placeholderData: keepPreviousData,
    enabled,
    // `QUALIFIED` is not polled: a lead can stay there after indexing errors.
    refetchInterval: (query) => {
      const items = query.state.data?.items ?? [];
      if (items.some((l) => isActiveLead(l.status))) return LEADS_ACTIVE_MS;
      if (items.some((l) => isSearchingContacts(l.contacts_status) || isResearchingAgain(l.research_status))) {
        return LEADS_CONTACTS_MS;
      }
      return false;
    },
  });
}

export function useLeadSearch(input: SearchInput, enabled: boolean) {
  return useQuery({
    queryKey: [...queryKeys.leads, "search", input],
    queryFn: ({ signal }) =>
      apiFetch(
        withQuery("/api/bff/leads/search", { q: input.q, min_score: input.minScore, limit: input.limit }),
        leadPageSchema,
        { signal },
      ),
    placeholderData: keepPreviousData,
    enabled: enabled && input.q.length >= 3 && input.q.length <= 500,
  });
}

export function useLeadDetail(leadId: string) {
  return useQuery({
    queryKey: queryKeys.lead(leadId),
    queryFn: ({ signal }) => apiFetch(`/api/bff/leads/${leadId}/detail`, leadDetailSchema, { signal }),
    refetchInterval: (query) => {
      const lead = query.state.data;
      if (!lead) return false;
      if (isActiveLead(lead.status)) return LEAD_DETAIL_ACTIVE_MS;
      if (lead.research_status === "RUNNING") return RESEARCH_RUNNING_MS;
      // Waiting for credits can take until the daily reset.
      return lead.research_status === "WAITING" ? LEADS_CONTACTS_MS : false;
    },
  });
}

/** Every lead that is being researched again. Shared by the top bar and the lead page. */
export function useResearchAgainQueue() {
  return useQuery({
    queryKey: queryKeys.researchAgain,
    queryFn: ({ signal }) => apiFetch("/api/bff/research-again", researchAgainQueueSchema, { signal }),
    refetchInterval: (query) =>
      query.state.data?.items.length ? RESEARCH_QUEUE_ACTIVE_MS : RESEARCH_QUEUE_IDLE_MS,
    retry: false,
  });
}

export function useRequestResearchAgain(leadId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () =>
      apiFetch(`/api/bff/leads/${leadId}/research-again`, researchAgainResponseSchema, { method: "POST" }),
    // After a refusal too: the page showed something that is no longer true.
    onSettled: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: queryKeys.researchAgain }),
        client.invalidateQueries({ queryKey: queryKeys.lead(leadId) }),
        client.invalidateQueries({ queryKey: queryKeys.leads }),
      ]),
  });
}

/**
 * Contacts are personal data: never reused, never retained, never refetched on
 * focus. While a search is in flight it is polled a bounded number of times.
 */
export function useContacts(leadId: string) {
  const client = useQueryClient();
  const [fetches, setFetches] = useState(0);
  const limit = MAX_CONTACT_POLLS + 1; // the first load, then the polls

  const query = useQuery({
    queryKey: queryKeys.contacts(leadId),
    queryFn: async ({ signal }) => {
      try {
        return await apiFetch(`/api/bff/leads/${leadId}/contacts`, contactListSchema, { signal });
      } finally {
        if (!signal.aborted) setFetches((value) => value + 1);
      }
    },
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: (current) =>
      current.state.data && isSearchingContacts(current.state.data.contacts_status) && fetches < limit
        ? CONTACT_POLL_MS
        : false,
  });

  const searching = query.data !== undefined && isSearchingContacts(query.data.contacts_status);

  const restart = useCallback(async () => {
    setFetches(0);
    await client.resetQueries({ queryKey: queryKeys.contacts(leadId) });
  }, [client, leadId]);

  return { query, capped: searching && fetches >= limit, restart };
}

export function useRequestContacts(leadId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () =>
      apiFetch(`/api/bff/leads/${leadId}/contacts/request`, contactRequestResponseSchema, {
        method: "POST",
      }),
    gcTime: 0,
    onSuccess: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: queryKeys.leads }),
        client.invalidateQueries({ queryKey: queryKeys.lead(leadId) }),
      ]),
  });
}

export function useDeleteSiteContact(leadId: string) {
  const client = useQueryClient();
  const key = queryKeys.contacts(leadId);
  return useMutation({
    mutationFn: (itemId: string) => apiDelete(`/api/bff/leads/${leadId}/contacts/site/${itemId}`),
    // The rollback snapshot holds personal data: do not keep it after the call.
    gcTime: 0,
    onMutate: async (itemId) => {
      await client.cancelQueries({ queryKey: key });
      const previous = client.getQueryData<ContactList>(key);
      client.setQueryData<ContactList>(key, (current) =>
        current
          ? {
              ...current,
              website: {
                channels: current.website.channels.filter((item) => item.id !== itemId),
                people: current.website.people.filter((item) => item.id !== itemId),
              },
            }
          : current,
      );
      return { previous };
    },
    onError: (_error, _itemId, context) => {
      if (context?.previous && client.getQueryState(key)) client.setQueryData(key, context.previous);
    },
    onSettled: () => client.invalidateQueries({ queryKey: key }),
  });
}

export function useDeleteContact(leadId: string) {
  const client = useQueryClient();
  const key = queryKeys.contacts(leadId);
  return useMutation({
    mutationFn: (contactId: string) => apiDelete(`/api/bff/leads/${leadId}/contacts/${contactId}`),
    // The rollback snapshot holds personal data: do not keep it after the call.
    gcTime: 0,
    onMutate: async (contactId) => {
      await client.cancelQueries({ queryKey: key });
      const previous = client.getQueryData<ContactList>(key);
      client.setQueryData<ContactList>(key, (current) =>
        current ? { ...current, items: current.items.filter((item) => item.id !== contactId) } : current,
      );
      return { previous };
    },
    onError: (_error, _contactId, context) => {
      // Only restore while the panel is still open and its query still exists.
      if (context?.previous && client.getQueryState(key)) client.setQueryData(key, context.previous);
    },
    onSettled: () => client.invalidateQueries({ queryKey: key }),
  });
}
