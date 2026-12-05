// @vitest-environment node
// T3: path and query input guards.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DELETE as removeContact } from "@/app/api/bff/leads/[leadId]/contacts/[contactId]/route";
import { GET as readDetail } from "@/app/api/bff/leads/[leadId]/detail/route";
import { GET as exportLeads } from "@/app/api/bff/leads/export/route";
import { GET as listLeads } from "@/app/api/bff/leads/route";
import { GET as search } from "@/app/api/bff/leads/search/route";
import { GET as readRun } from "@/app/api/bff/runs/[runId]/route";
import { GET as listRuns, POST as createRun } from "@/app/api/bff/runs/route";
import { parseServerEnv, ServerConfigError } from "@/lib/server/config";
import {
  LEAD_ID,
  RUN_ID,
  browserRequest,
  csrfHeaders,
  mockUpstream,
  params,
  stubServerEnv,
  upstreamJson,
} from "../support/bff";

describe("T3 input guards", () => {
  let upstream: ReturnType<typeof mockUpstream>;

  beforeEach(() => {
    stubServerEnv();
    vi.spyOn(console, "info").mockImplementation(() => {});
    upstream = mockUpstream(() => upstreamJson({}));
  });

  it.each(["../meta", "abc", `${LEAD_ID}/x`, "g".repeat(36), `${LEAD_ID}?a=1`])(
    "refuses the id %s without calling upstream",
    async (bad) => {
      const responses = await Promise.all([
        readRun(browserRequest("/x"), params({ runId: bad })),
        readDetail(browserRequest("/x"), params({ leadId: bad })),
        removeContact(
          browserRequest("/x", { method: "DELETE", headers: csrfHeaders }),
          params({ leadId: LEAD_ID, contactId: bad }),
        ),
      ]);

      expect(responses.map((response) => response.status)).toEqual([400, 400, 400]);
      expect(upstream).not.toHaveBeenCalled();
    },
  );

  it.each([
    [listRuns, "status=DONE"],
    [listRuns, "limit=0"],
    [listRuns, "limit=101"],
    [listRuns, "cursor=%2F..%2F"],
    [listLeads, "min_score=11"],
    [listLeads, "min_score=1.5"],
    [listLeads, "run_id=nope"],
    [listLeads, "contacts_status=found"],
    [listLeads, "status=QUALIFIED&status=FAILED"],
    [search, ""],
    [search, "q=ab"],
    [search, `q=${"a".repeat(501)}`],
    [search, "q=abc&limit=51"],
    [exportLeads, "status="],
  ])("rejects an invalid query (%#)", async (route, query) => {
    const response = await route(browserRequest(`/x?${query}`));

    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ detail: "invalid query" });
    expect(upstream).not.toHaveBeenCalled();
  });

  it("drops unknown parameters and keeps allowed ones", async () => {
    await listLeads(
      browserRequest(`/x?status=QUALIFIED&min_score=7&run_id=${RUN_ID}&admin=1&api_key=x`),
    );

    const url = new URL(String(upstream.mock.calls[0]?.[0]));
    expect(Object.fromEntries(url.searchParams)).toEqual({
      status: "QUALIFIED",
      min_score: "7",
      run_id: RUN_ID,
    });
  });

  it("does not let export take paging parameters", async () => {
    await exportLeads(browserRequest("/x?limit=5&cursor=abc"));

    expect(String(upstream.mock.calls[0]?.[0])).toBe("http://api.test:8000/v1/leads/export");
  });

  it.each([true, false])("caps a POST body at 1 MiB (declared length: %s)", async (declared) => {
    const body = "x".repeat(1024 * 1024 + 1);
    const headers: Record<string, string> = { ...csrfHeaders };
    if (declared) headers["content-length"] = String(body.length);

    const response = await createRun(browserRequest("/x", { method: "POST", headers, body }));

    expect(response.status).toBe(413);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("names bad environment fields and never their values", () => {
    const env = { LEADGEN_API_KEY: "short-secret", UI_BASIC_AUTH_USER: "operator" };

    expect(() => parseServerEnv(env)).toThrow(ServerConfigError);
    expect(() => parseServerEnv(env)).toThrow(/LEADGEN_API_KEY, UI_BASIC_AUTH_PASSWORD/);
    expect(() => parseServerEnv(env)).not.toThrow(/short-secret/);
  });

  it("applies defaults and rejects origins with a path", () => {
    const env = {
      LEADGEN_API_KEY: "k".repeat(32),
      UI_BASIC_AUTH_USER: "operator",
      UI_BASIC_AUTH_PASSWORD: "p".repeat(24),
    };

    expect(parseServerEnv(env)).toMatchObject({
      apiUrl: "http://api:8000",
      allowedOrigins: ["http://127.0.0.1:3000", "http://localhost:3000"],
    });
    expect(() => parseServerEnv({ ...env, UI_ALLOWED_ORIGINS: "http://x.test/path" })).toThrow(
      /UI_ALLOWED_ORIGINS/,
    );
  });
});
