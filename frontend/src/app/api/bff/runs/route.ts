import { QUERY_RULES, filterQuery, handle, invalidQuery, readBody } from "@/lib/server/guards";
import { forward, jsonResponse } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

const ROUTE = "/api/bff/runs";

export function GET(request: Request): Promise<Response> {
  return handle(request, ROUTE, async () => {
    const query = filterQuery(new URL(request.url).searchParams, QUERY_RULES.runs);
    return query ? forward({ path: "/v1/runs", query }) : invalidQuery();
  });
}

export function POST(request: Request): Promise<Response> {
  return handle(request, ROUTE, async () => {
    const read = await readBody(request);
    if (!read.ok) return jsonResponse({ detail: "request too large" }, 413);
    return forward({ method: "POST", path: "/v1/runs", body: read.body });
  });
}
