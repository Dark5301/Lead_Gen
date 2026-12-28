"use client";

import { LoaderCircle } from "lucide-react";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import { Popover } from "@/components/ui/popover";
import { useResearchAgainQueue } from "@/lib/api/queries";
import { queueText } from "@/lib/research";

/** The leads being researched again; hidden when there are none. */
export function ResearchCounter() {
  const { data } = useResearchAgainQueue();
  const text = data ? queueText(data) : null;
  if (!data || text === null) return null;
  return (
    <Popover
      trigger={
        <Button variant="outline" size="sm">
          <LoaderCircle aria-hidden /> Researching again: {text}
        </Button>
      }
    >
      <ul className="space-y-2">
        {data.items.map((item) => (
          <li key={item.id} className="flex items-center justify-between gap-3">
            <Link href={`/leads/${item.id}`} className="min-w-0 truncate font-mono text-[13px] hover:underline">
              {item.domain}
            </Link>
            <span className="shrink-0 text-xs text-muted-foreground">
              {item.research_status === "RUNNING"
                ? "Running"
                : data.credits_short
                  ? "Waiting for credits"
                  : "Waiting"}
            </span>
          </li>
        ))}
      </ul>
    </Popover>
  );
}
