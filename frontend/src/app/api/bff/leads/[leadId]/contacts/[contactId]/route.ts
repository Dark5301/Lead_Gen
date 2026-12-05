import { handle, invalidId } from "@/lib/server/guards";
import { buildPath, forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

export function DELETE(
  request: Request,
  context: { params: Promise<{ leadId: string; contactId: string }> },
): Promise<Response> {
  return handle(request, "/api/bff/leads/[leadId]/contacts/[contactId]", async () => {
    const { leadId, contactId } = await context.params;
    const path = buildPath("/v1/leads/{lead_id}/contacts/{contact_id}", {
      lead_id: leadId,
      contact_id: contactId,
    });
    return path ? forward({ method: "DELETE", path, requireNoStore: true }) : invalidId();
  });
}
