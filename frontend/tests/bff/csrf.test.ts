// @vitest-environment node
// T4: state changes need a same-origin, explicitly marked request.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DELETE as removeContact } from "@/app/api/bff/leads/[leadId]/contacts/[contactId]/route";
import { DELETE as removeSiteContact } from "@/app/api/bff/leads/[leadId]/contacts/site/[itemId]/route";
import { POST as requestContacts } from "@/app/api/bff/leads/[leadId]/contacts/request/route";
import { POST as researchAgain } from "@/app/api/bff/leads/[leadId]/research-again/route";
import { POST as createRun } from "@/app/api/bff/runs/route";
import {
  CONTACT_ID,
  LEAD_ID,
  ORIGIN,
  browserRequest,
  mockUpstream,
  params,
  stubServerEnv,
  upstreamJson,
} from "../support/bff";

const routes = {
  createRun: (headers: Record<string, string>) =>
    createRun(browserRequest("/x", { method: "POST", headers, body: "{}" })),
  requestContacts: (headers: Record<string, string>) =>
    requestContacts(browserRequest("/x", { method: "POST", headers }), params({ leadId: LEAD_ID })),
  researchAgain: (headers: Record<string, string>) =>
    researchAgain(browserRequest("/x", { method: "POST", headers }), params({ leadId: LEAD_ID })),
  removeContact: (headers: Record<string, string>) =>
    removeContact(
      browserRequest("/x", { method: "DELETE", headers }),
      params({ leadId: LEAD_ID, contactId: CONTACT_ID }),
    ),
  removeSiteContact: (headers: Record<string, string>) =>
    removeSiteContact(
      browserRequest("/x", { method: "DELETE", headers }),
      params({ leadId: LEAD_ID, itemId: CONTACT_ID }),
    ),
};

const refused: [string, Record<string, string>][] = [
  ["no marker header", { origin: ORIGIN }],
  ["wrong marker value", { "x-leadgen-csrf": "true" }],
  ["cross-site fetch", { "x-leadgen-csrf": "1", "sec-fetch-site": "cross-site" }],
  ["same-site fetch", { "x-leadgen-csrf": "1", "sec-fetch-site": "same-site" }],
  ["foreign origin", { "x-leadgen-csrf": "1", origin: "https://evil.example" }],
  ["opaque origin", { "x-leadgen-csrf": "1", origin: "null" }],
];

describe.each(Object.entries(routes))("T4 CSRF on %s", (_name, call) => {
  let upstream: ReturnType<typeof mockUpstream>;

  beforeEach(() => {
    stubServerEnv();
    vi.spyOn(console, "info").mockImplementation(() => {});
    upstream = mockUpstream(() => upstreamJson({}, 202, { "cache-control": "no-store" }));
  });

  it.each(refused)("refuses: %s", async (_case, headers) => {
    const response = await call(headers);

    expect(response.status).toBe(403);
    expect(await response.json()).toEqual({ detail: "csrf" });
    expect(upstream).not.toHaveBeenCalled();
  });

  it.each<[string, Record<string, string>]>([
    ["marker only", { "x-leadgen-csrf": "1" }],
    ["allowed origin", { "x-leadgen-csrf": "1", origin: "http://localhost:3000", "sec-fetch-site": "same-origin" }],
  ])("allows: %s", async (_case, headers) => {
    const response = await call(headers);

    expect(response.status).toBe(202);
    expect(upstream).toHaveBeenCalledTimes(1);
  });
});
