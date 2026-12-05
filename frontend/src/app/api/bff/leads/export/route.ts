import { QUERY_RULES, filterQuery, handle, invalidQuery } from "@/lib/server/guards";
import { EXPORT_TIMEOUT_MS, forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

export function GET(request: Request): Promise<Response> {
  return handle(request, "/api/bff/leads/export", async () => {
    const query = filterQuery(new URL(request.url).searchParams, QUERY_RULES.export);
    return query
      ? forward({ path: "/v1/leads/export", query, timeoutMs: EXPORT_TIMEOUT_MS })
      : invalidQuery();
  });
}
