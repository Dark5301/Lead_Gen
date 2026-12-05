// @vitest-environment node
// T1: nothing the browser sends travels upstream.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { POST as requestContacts } from "@/app/api/bff/leads/[leadId]/contacts/request/route";
import { GET as listRuns, POST as createRun } from "@/app/api/bff/runs/route";
import {
  API_KEY,
  LEAD_ID,
  browserRequest,
  csrfHeaders,
  mockUpstream,
  params,
  stubServerEnv,
  upstreamJson,
} from "../support/bff";

const hostile = {
  cookie: "session=stolen",
  authorization: "Basic c2VjcmV0",
  "x-api-key": "attacker-key",
  "x-request-id": "attacker-id",
  "x-forwarded-for": "10.0.0.1",
};

function sent(mock: ReturnType<typeof mockUpstream>) {
  const [url, init] = mock.mock.calls[0] ?? [];
  return { url: String(url), init: init as RequestInit, headers: init?.headers as Record<string, string> };
}

describe("T1 outgoing headers", () => {
  beforeEach(() => {
    stubServerEnv();
    vi.spyOn(console, "info").mockImplementation(() => {});
  });

  it("builds headers from scratch on a read", async () => {
    const upstream = mockUpstream(() => upstreamJson({ items: [], next_cursor: null }));

    await listRuns(browserRequest("/api/bff/runs", { headers: hostile }));

    const { url, headers } = sent(upstream);
    expect(url).toBe("http://api.test:8000/v1/runs");
    expect(Object.keys(headers).sort()).toEqual(["Accept", "X-API-Key", "X-Request-ID"]);
    expect(headers["X-API-Key"]).toBe(API_KEY);
    expect(headers["X-Request-ID"]).toMatch(/^[0-9a-f-]{36}$/);
  });

  it("adds Content-Type only when there is a body", async () => {
    const upstream = mockUpstream(() => upstreamJson({}, 202));

    await createRun(
      browserRequest("/api/bff/runs", {
        method: "POST",
        headers: { ...hostile, ...csrfHeaders, "content-type": "text/evil" },
        body: '{"mode":"seed"}',
      }),
    );

    const { headers, init } = sent(upstream);
    expect(headers["Content-Type"]).toBe("application/json");
    expect(init.body).toBe('{"mode":"seed"}');
    expect(JSON.stringify(headers)).not.toMatch(/stolen|attacker|c2VjcmV0/);
  });

  it("sends no body or Content-Type for a contact request", async () => {
    const upstream = mockUpstream(() => upstreamJson({}, 202));

    await requestContacts(
      browserRequest("/x", { method: "POST", headers: csrfHeaders }),
      params({ leadId: LEAD_ID }),
    );

    const { url, headers, init } = sent(upstream);
    expect(url).toBe(`http://api.test:8000/v1/leads/${LEAD_ID}/contacts/request`);
    expect(headers).not.toHaveProperty("Content-Type");
    expect(init.body).toBeUndefined();
  });

  it("logs only method, route template, status and duration", async () => {
    const log = vi.spyOn(console, "info").mockImplementation(() => {});
    mockUpstream(() => upstreamJson({}, 202));

    await requestContacts(
      browserRequest(`/api/bff/leads/${LEAD_ID}/contacts/request?q=person@example.com`, {
        method: "POST",
        headers: csrfHeaders,
      }),
      params({ leadId: LEAD_ID }),
    );

    expect(log).toHaveBeenCalledTimes(1);
    expect(log.mock.calls[0]?.[0]).toMatch(
      /^bff method=POST route=\/api\/bff\/leads\/\[leadId\]\/contacts\/request status=202 ms=\d+$/,
    );
  });
});
