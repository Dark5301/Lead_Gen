"use client";

import { Maximize2 } from "lucide-react";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import { Sheet } from "@/components/ui/sheet";
import { LeadDossier } from "./lead-dossier";

export function DossierDrawer({ leadId, onClose }: { leadId: string | null; onClose: () => void }) {
  return (
    <Sheet open={leadId !== null} onOpenChange={(open) => !open && onClose()} title="Lead dossier" widthClass="max-w-[760px]">
      {leadId ? (
        <div className="space-y-4">
          <Button asChild variant="ghost" size="sm">
            <Link href={`/leads/${leadId}`}>
              <Maximize2 aria-hidden /> Open full page
            </Link>
          </Button>
          <LeadDossier key={leadId} leadId={leadId} />
        </div>
      ) : null}
    </Sheet>
  );
}
