"use client";

import type { Route } from "next";
import { useRouter, useSearchParams } from "next/navigation";
import { useTransition } from "react";
import { DossierDrawer } from "@/components/dossier/dossier-drawer";
import { Segmented } from "@/components/ui/segmented";
import { BrowsePanel } from "./browse-panel";
import { SearchPanel } from "./search-panel";
import { leadsHref, parseLeadsState, type LeadsUrlState } from "./url-state";

const MODES = [
  { value: "browse", label: "Browse" },
  { value: "search", label: "Search" },
] as const;

export function LeadsWorkbench() {
  const router = useRouter();
  const state = parseLeadsState(useSearchParams());
  const [pending, startTransition] = useTransition();

  const update = (patch: Partial<LeadsUrlState>) =>
    startTransition(() => router.replace(leadsHref({ ...state, ...patch }) as Route, { scroll: false }));
  const open = (lead: string) => router.push(leadsHref({ ...state, lead }) as Route, { scroll: false });

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-xl font-semibold">Leads</h1>
        <Segmented label="Lead view" value={state.mode} options={MODES} onChange={(mode) => update({ mode })} />
      </div>
      {state.mode === "browse" ? (
        <BrowsePanel state={state} update={update} pending={pending} onOpen={open} />
      ) : (
        <SearchPanel state={state} update={update} pending={pending} onOpen={open} />
      )}
      <DossierDrawer leadId={state.lead} onClose={() => update({ lead: null })} />
    </div>
  );
}
