"use client";

import * as PopoverPrimitive from "@radix-ui/react-popover";

export function Popover({ trigger, children }: { trigger: React.ReactElement; children: React.ReactNode }) {
  return (
    <PopoverPrimitive.Root>
      <PopoverPrimitive.Trigger asChild>{trigger}</PopoverPrimitive.Trigger>
      <PopoverPrimitive.Portal>
        <PopoverPrimitive.Content
          align="end"
          sideOffset={8}
          className="z-50 w-80 animate-fade-in rounded-lg border bg-card p-4 shadow-xl"
        >
          {children}
        </PopoverPrimitive.Content>
      </PopoverPrimitive.Portal>
    </PopoverPrimitive.Root>
  );
}
