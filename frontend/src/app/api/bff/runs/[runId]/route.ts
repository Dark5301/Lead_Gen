import { handle, invalidId } from "@/lib/server/guards";
import { buildPath, forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

export function GET(
  request: Request,
  context: { params: Promise<{ runId: string }> },
): Promise<Response> {
  return handle(request, "/api/bff/runs/[runId]", async () => {
    const { runId } = await context.params;
    const path = buildPath("/v1/runs/{run_id}", { run_id: runId });
    return path ? forward({ path }) : invalidId();
  });
}
