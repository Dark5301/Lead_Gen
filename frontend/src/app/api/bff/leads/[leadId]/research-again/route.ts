import { handle, invalidId } from "@/lib/server/guards";
import { buildPath, forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

export function POST(
  request: Request,
  context: { params: Promise<{ leadId: string }> },
): Promise<Response> {
  return handle(request, "/api/bff/leads/[leadId]/research-again", async () => {
    const { leadId } = await context.params;
    const path = buildPath("/v1/leads/{lead_id}/research-again", { lead_id: leadId });
    // The upstream route takes no body, so none is forwarded.
    return path ? forward({ method: "POST", path }) : invalidId();
  });
}
