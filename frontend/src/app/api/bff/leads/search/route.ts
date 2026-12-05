import { QUERY_RULES, filterQuery, handle, invalidQuery } from "@/lib/server/guards";
import { forward } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

export function GET(request: Request): Promise<Response> {
  return handle(request, "/api/bff/leads/search", async () => {
    const query = filterQuery(new URL(request.url).searchParams, QUERY_RULES.search, ["q"]);
    return query ? forward({ path: "/v1/leads/search", query }) : invalidQuery();
  });
}
