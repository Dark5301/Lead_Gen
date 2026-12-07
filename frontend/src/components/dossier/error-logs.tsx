"use client";

import { CollapsibleSection } from "@/components/ui/collapsible";
import { Tooltip } from "@/components/ui/tooltip";
import type { ErrorLogEntry } from "@/lib/api/schemas";
import { formatDateTime } from "@/lib/format";
import { errorTypeLabel } from "@/lib/status";

function ErrorType({ type }: { type: string }) {
  const label = errorTypeLabel(type);
  if (label === type) return <span className="font-mono">{type}</span>;
  return (
    <Tooltip content={<span className="font-mono">{type}</span>}>
      <span tabIndex={0} className="rounded">
        {label}
      </span>
    </Tooltip>
  );
}

export function ErrorLogs({ entries }: { entries: readonly ErrorLogEntry[] }) {
  if (entries.length === 0) return null;
  return (
    <CollapsibleSection title={`Error log (${entries.length})`}>
      <div className="overflow-x-auto">
        <table className="w-full text-left">
          <thead className="text-xs text-muted-foreground">
            <tr>
              {["At", "Stage", "Type", "Attempt", "Retryable", "Message"].map((column) => (
                <th key={column} scope="col" className="py-1 pr-3 font-medium">
                  {column}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {entries.map((entry, index) => (
              <tr key={index} className="border-t align-top">
                <td className="whitespace-nowrap py-2 pr-3 font-mono">{formatDateTime(entry.at)}</td>
                <td className="py-2 pr-3">{entry.stage}</td>
                <td className="py-2 pr-3">
                  <ErrorType type={entry.error_type} />
                </td>
                <td className="py-2 pr-3 font-mono">{entry.attempt}</td>
                <td className="py-2 pr-3">{entry.retryable ? "Yes" : "No"}</td>
                <td className="min-w-48 whitespace-pre-wrap break-words py-2">{entry.message}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </CollapsibleSection>
  );
}
