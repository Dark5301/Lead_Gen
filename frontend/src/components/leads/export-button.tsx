"use client";

import { Download } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { fetchCsv, withQuery } from "@/lib/api/client";
import type { LeadFilters } from "@/lib/api/queries";
import { errorMessage } from "@/components/common/states";

function save(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}

export function ExportButton({ filters }: { filters: LeadFilters }) {
  const [pending, setPending] = useState(false);

  async function run() {
    setPending(true);
    try {
      const file = await fetchCsv(
        withQuery("/api/bff/leads/export", {
          status: filters.status,
          min_score: filters.minScore,
          contacts_status: filters.contactsStatus,
          run_id: filters.runId,
        }),
      );
      save(file.blob, file.filename);
      if (file.truncated) {
        toast.warning(`Export truncated at ${file.rows ?? "the row limit"} rows. Narrow the filters.`);
      } else {
        toast.success("Export downloaded");
      }
    } catch (error) {
      toast.error(`Export failed: ${errorMessage(error)}`);
    } finally {
      setPending(false);
    }
  }

  return (
    <Button variant="outline" disabled={pending} onClick={() => void run()}>
      <Download aria-hidden />
      {pending ? "Exporting…" : "Export CSV"}
    </Button>
  );
}
