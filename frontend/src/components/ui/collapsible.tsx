"use client";

import * as CollapsiblePrimitive from "@radix-ui/react-collapsible";
import { ChevronDown } from "lucide-react";

/** A titled section, collapsed until the operator opens it. */
export function CollapsibleSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <CollapsiblePrimitive.Root className="rounded-lg border bg-card">
      <CollapsiblePrimitive.Trigger className="group flex w-full items-center justify-between p-4 text-left text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        {title}
        <ChevronDown
          className="size-4 transition-transform group-data-[state=open]:rotate-180"
          aria-hidden
        />
      </CollapsiblePrimitive.Trigger>
      <CollapsiblePrimitive.Content className="px-4 pb-4">{children}</CollapsiblePrimitive.Content>
    </CollapsiblePrimitive.Root>
  );
}
