import Link from "next/link";
import { cn } from "@/components/ui/cn";
import type { LeadRead } from "@/lib/api/schemas";

interface DuplicateLinkProps {
  duplicate: LeadRead["possible_duplicate_of"];
  className?: string;
}

/** "Possible duplicate of epco.co", leading to that lead; nothing for other leads. */
export function DuplicateLink({ duplicate, className }: DuplicateLinkProps) {
  if (duplicate === null) return null;
  return (
    <Link
      href={`/leads/${duplicate.id}`}
      // Inside a table row the click would also open the row's own lead.
      onClick={(event) => event.stopPropagation()}
      className={cn("text-xs text-amber-700 underline-offset-2 hover:underline dark:text-amber-300", className)}
    >
      Possible duplicate of {duplicate.domain}
    </Link>
  );
}
