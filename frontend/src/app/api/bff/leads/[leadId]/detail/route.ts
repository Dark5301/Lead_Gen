import { handle, invalidId } from "@/lib/server/guards";
import { buildPath, forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

export function GET(
  request: Request,
  context: { params: Promise<{ leadId: string }> },
): Promise<Response> {
  return handle(request, "/api/bff/leads/[leadId]/detail", async () => {
    const { leadId } = await context.params;
    const path = buildPath("/v1/leads/{lead_id}/detail", { lead_id: leadId });
    return path ? forward({ path }) : invalidId();
  });
}
