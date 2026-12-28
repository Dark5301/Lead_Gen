import { handle } from "@/lib/server/guards";
import { forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

export function GET(request: Request): Promise<Response> {
  return handle(request, "/api/bff/research-again", () => forward({ path: "/v1/research-again" }));
}
