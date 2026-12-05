import { Suspense } from "react";
import { LeadsWorkbench } from "@/components/leads/leads-workbench";
import { Skeleton } from "@/components/ui/skeleton";

export default function LeadsPage() {
  return (
    <Suspense fallback={<Skeleton className="h-64 w-full" />}>
      <LeadsWorkbench />
    </Suspense>
  );
}
