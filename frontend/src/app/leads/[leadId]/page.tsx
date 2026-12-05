import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { notFound } from "next/navigation";
import { LeadDossier } from "@/components/dossier/lead-dossier";
import { isUuid } from "@/lib/format";

export default async function LeadPage({ params }: { params: Promise<{ leadId: string }> }) {
  const { leadId } = await params;
  if (!isUuid(leadId)) notFound();
  return (
    <div className="mx-auto max-w-[760px] space-y-4">
      <Link href="/leads" className="inline-flex items-center gap-1 text-muted-foreground hover:text-foreground">
        <ArrowLeft className="size-4" aria-hidden /> Leads
      </Link>
      <LeadDossier key={leadId} leadId={leadId} />
    </div>
  );
}
