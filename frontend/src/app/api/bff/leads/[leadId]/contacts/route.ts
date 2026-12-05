import { handle, invalidId } from "@/lib/server/guards";
import { buildPath, forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

export function GET(
  request: Request,
  context: { params: Promise<{ leadId: string }> },
): Promise<Response> {
  return handle(request, "/api/bff/leads/[leadId]/contacts", async () => {
    const { leadId } = await context.params;
    const path = buildPath("/v1/leads/{lead_id}/contacts", { lead_id: leadId });
    return path ? forward({ path, requireNoStore: true }) : invalidId();
  });
}
