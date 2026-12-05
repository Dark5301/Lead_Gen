import { systemMetaSchema, type SystemStatus } from "@/lib/api/schemas";
import { handle } from "@/lib/server/guards";
import { callUpstream, jsonResponse } from "@/lib/server/upstream";

export const dynamic = "force-dynamic";

async function probe(path: "/healthz" | "/readyz", timeoutMs: number): Promise<boolean> {
  try {
    const response = await callUpstream({ path, timeoutMs });
    await response.arrayBuffer();
    return response.status === 200;
  } catch {
    return false;
  }
}

async function readMeta(): Promise<Pick<SystemStatus, "meta" | "meta_error">> {
  try {
    const response = await callUpstream({ path: "/v1/meta", timeoutMs: 3_000 });
    if (response.status === 401) return { meta: null, meta_error: "api key rejected" };
    if (!response.ok) return { meta: null, meta_error: "meta unavailable" };
    const parsed = systemMetaSchema.safeParse(await response.json());
    return parsed.success
      ? { meta: parsed.data, meta_error: null }
      : { meta: null, meta_error: "unexpected meta response" };
  } catch {
    return { meta: null, meta_error: "meta unavailable" };
  }
}

export function GET(request: Request): Promise<Response> {
  return handle(request, "/api/bff/system", async () => {
    const [healthy, ready, meta] = await Promise.all([
      probe("/healthz", 2_000),
      probe("/readyz", 3_000),
      readMeta(),
    ]);
    const body: SystemStatus = {
      api: healthy ? "up" : "down",
      db: !healthy ? "unknown" : ready ? "up" : "down",
      ...meta,
    };
    return jsonResponse(body, 200);
  });
}
