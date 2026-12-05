import { Suspense } from "react";
import { RunsView } from "@/components/runs/runs-view";
import { Skeleton } from "@/components/ui/skeleton";

export default function RunsPage() {
  return (
    <Suspense fallback={<Skeleton className="h-64 w-full" />}>
      <RunsView />
    </Suspense>
  );
}
