import { handle, invalidId } from "@/lib/server/guards";
import { buildPath, forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

/** Delete one website contact; the API suppresses an email it held. */
export function DELETE(
  request: Request,
  context: { params: Promise<{ leadId: string; itemId: string }> },
): Promise<Response> {
  return handle(request, "/api/bff/leads/[leadId]/contacts/site/[itemId]", async () => {
    const { leadId, itemId } = await context.params;
    const path = buildPath("/v1/leads/{lead_id}/contacts/site/{item_id}", {
      lead_id: leadId,
      item_id: itemId,
    });
    return path ? forward({ method: "DELETE", path, requireNoStore: true }) : invalidId();
  });
}
