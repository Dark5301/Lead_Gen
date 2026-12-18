// @vitest-environment node
// T5: upstream failures become a small fixed set of answers.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { GET as readContacts } from "@/app/api/bff/leads/[leadId]/contacts/route";
import { GET as listRuns, POST as createRun } from "@/app/api/bff/runs/route";
import { GET as system } from "@/app/api/bff/system/route";
import {
  LEAD_ID,
  browserRequest,
  csrfHeaders,
  mockUpstream,
  params,
  stubServerEnv,
  upstreamJson,
} from "../support/bff";

const post = () => createRun(browserRequest("/x", { method: "POST", headers: csrfHeaders, body: "{}" }));

async function outcome(response: Response) {
  return [response.status, await response.json()] as const;
}

describe("T5 error mapping", () => {
  beforeEach(() => {
    stubServerEnv();
    vi.spyOn(console, "info").mockImplementation(() => {});
  });

  it("turns 401 into 502 api key rejected", async () => {
    mockUpstream(() => upstreamJson({ detail: "unauthorized" }, 401, { "www-authenticate": "ApiKey" }));

    const response = await listRuns(browserRequest("/x"));

    expect(response.headers.get("www-authenticate")).toBeNull();
    expect(await outcome(response)).toEqual([502, { detail: "api key rejected" }]);
  });

  it("passes a contacts 403 through", async () => {
    mockUpstream(() => upstreamJson({ detail: "contacts require api key" }, 403));

    const response = await readContacts(browserRequest("/x"), params({ leadId: LEAD_ID }));

    expect(await outcome(response)).toEqual([403, { detail: "contacts require api key" }]);
  });

  it("passes rejected seed inputs through", async () => {
    const body = { detail: "no valid seed domains", rejected_inputs: ["nope"] };
    mockUpstream(() => upstreamJson(body, 422));

    expect(await outcome(await post())).toEqual([422, body]);
  });

  it("explains too many seed domains", async () => {
    mockUpstream(() => upstreamJson({ detail: "too many seed domains", count: 23, limit: 20 }, 422));

    expect(await outcome(await post())).toEqual([
      422,
      { detail: "Too many domains: 23 after removing duplicates; the limit is 20 per run.", count: 23, limit: 20 },
    ]);
  });

  it("does not trust a malformed too-many body", async () => {
    mockUpstream(() => upstreamJson({ detail: "too many seed domains", count: "<b>", limit: 20 }, 422));

    expect(await outcome(await post())).toEqual([422, { detail: "validation error", fields: [] }]);
  });

  it("strips submitted input from validation errors", async () => {
    mockUpstream(() =>
      upstreamJson(
        { detail: [{ type: "x", loc: ["body", "sector"], msg: "too short", input: "SECRET", ctx: {} }] },
        422,
      ),
    );

    expect(await outcome(await post())).toEqual([
      422,
      { detail: "validation error", fields: [{ loc: ["body", "sector"], msg: "too short" }] },
    ]);
  });

  it("shortens a 5xx detail and keeps retry-after", async () => {
    mockUpstream(() => upstreamJson({ detail: "d".repeat(900), trace: "internal" }, 503, { "retry-after": "5" }));

    const response = await listRuns(browserRequest("/x"));

    expect(response.headers.get("retry-after")).toBe("5");
    expect(await outcome(response)).toEqual([503, { detail: "d".repeat(200) }]);
  });

  it("replaces a non-JSON 5xx body", async () => {
    mockUpstream(() => new Response("<html>stack</html>", { status: 500 }));

    expect(await outcome(await listRuns(browserRequest("/x")))).toEqual([500, { detail: "api error" }]);
  });

  it("never follows or forwards a redirect", async () => {
    mockUpstream(() => new Response(null, { status: 307, headers: { location: "http://evil" } }));

    const response = await listRuns(browserRequest("/x"));

    expect(response.headers.get("location")).toBeNull();
    expect(response.status).toBe(502);
  });

  it.each([
    [new TypeError("fetch failed"), 502, "api unreachable"],
    [new DOMException("timed out", "TimeoutError"), 504, "api timeout"],
  ])("maps a transport failure (%#)", async (error, status, detail) => {
    mockUpstream(() => Promise.reject(error));

    expect(await outcome(await listRuns(browserRequest("/x")))).toEqual([status, { detail }]);
  });

  it("reports each dependency in the system answer", async () => {
    const timeouts = vi.spyOn(AbortSignal, "timeout");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request) => {
        const url = String(input);
        if (url.endsWith("/healthz")) return upstreamJson({ status: "ok" });
        if (url.endsWith("/readyz")) return upstreamJson({ status: "unavailable" }, 503);
        return upstreamJson({ detail: "unauthorized" }, 401);
      }),
    );

    const response = await system(browserRequest("/api/bff/system"));

    expect(await outcome(response)).toEqual([
      200,
      { api: "up", db: "down", meta: null, meta_error: "api key rejected" },
    ]);
    expect(timeouts.mock.calls.map((call) => call[0])).toEqual([2000, 3000, 3000]);
  });

  it("marks everything unknown when the API is down", async () => {
    mockUpstream(() => Promise.reject(new TypeError("fetch failed")));

    const response = await system(browserRequest("/api/bff/system"));

    expect(await response.json()).toMatchObject({ api: "down", db: "unknown", meta: null });
  });
});
