import { notFound } from "next/navigation";
import { RunDetailView } from "@/components/runs/run-detail-view";
import { isUuid } from "@/lib/format";

export default async function RunPage({ params }: { params: Promise<{ runId: string }> }) {
  const { runId } = await params;
  if (!isUuid(runId)) notFound();
  return <RunDetailView runId={runId} />;
}
