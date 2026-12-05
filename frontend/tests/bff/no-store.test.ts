// @vitest-environment node
// T2: nothing is cached, and contact answers must say so themselves.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DELETE as removeContact } from "@/app/api/bff/leads/[leadId]/contacts/[contactId]/route";
import { GET as readContacts } from "@/app/api/bff/leads/[leadId]/contacts/route";
import { GET as listLeads } from "@/app/api/bff/leads/route";
import { GET as health } from "@/app/api/health/self/route";
import {
  CONTACT_ID,
  LEAD_ID,
  browserRequest,
  csrfHeaders,
  mockUpstream,
  params,
  stubServerEnv,
  upstreamJson,
} from "../support/bff";

describe("T2 no-store", () => {
  beforeEach(() => {
    stubServerEnv();
    vi.spyOn(console, "info").mockImplementation(() => {});
  });

  it("calls upstream without caching or following redirects", async () => {
    const upstream = mockUpstream(() => upstreamJson({}, 200, { "cache-control": "max-age=600" }));

    const response = await listLeads(browserRequest("/api/bff/leads"));

    expect(upstream.mock.calls[0]?.[1]).toMatchObject({ cache: "no-store", redirect: "manual" });
    expect(upstream.mock.calls[0]?.[1]?.signal).toBeInstanceOf(AbortSignal);
    expect(response.headers.get("cache-control")).toBe("no-store");
  });

  it.each([200, 404, 500])("marks a %i answer no-store", async (status) => {
    mockUpstream(() => upstreamJson({ detail: "x" }, status));

    const response = await listLeads(browserRequest("/api/bff/leads"));

    expect(response.headers.get("cache-control")).toBe("no-store");
  });

  it("passes contacts through when upstream forbids caching", async () => {
    mockUpstream(() => upstreamJson({ items: [] }, 200, { "cache-control": "no-store" }));

    const response = await readContacts(browserRequest("/x"), params({ leadId: LEAD_ID }));

    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
  });

  it("fails closed when a contact answer omits no-store", async () => {
    mockUpstream(() => upstreamJson({ items: [{ email: "a@example.com" }] }));

    const response = await readContacts(browserRequest("/x"), params({ leadId: LEAD_ID }));

    expect(response.status).toBe(502);
    expect(await response.text()).not.toContain("example.com");
  });

  it("forwards a 204 delete with no body", async () => {
    mockUpstream(() => upstreamJson(null, 204, { "cache-control": "no-store" }));

    const response = await removeContact(
      browserRequest("/x", { method: "DELETE", headers: csrfHeaders }),
      params({ leadId: LEAD_ID, contactId: CONTACT_ID }),
    );

    expect(response.status).toBe(204);
    expect(await response.text()).toBe("");
  });

  it("keeps the healthcheck uncached", () => {
    expect(health().headers.get("cache-control")).toBe("no-store");
  });
});
