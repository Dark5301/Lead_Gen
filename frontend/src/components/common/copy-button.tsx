"use client";

import { Copy } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";

/**
 * Copy text and confirm with a fixed message. The toast never repeats what was
 * copied, because that may be an email address or a phone number.
 */
export async function copyText(value: string, confirmation: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(value);
    toast.success(confirmation);
  } catch {
    toast.error("Copy failed. The clipboard needs HTTPS or localhost.");
  }
}

interface CopyButtonProps {
  value: string;
  label: string;
  confirmation: string;
  text?: string;
}

export function CopyButton({ value, label, confirmation, text }: CopyButtonProps) {
  return (
    <Button
      variant={text ? "outline" : "ghost"}
      size={text ? "sm" : "icon"}
      aria-label={label}
      onClick={() => void copyText(value, confirmation)}
    >
      <Copy aria-hidden />
      {text}
    </Button>
  );
}
