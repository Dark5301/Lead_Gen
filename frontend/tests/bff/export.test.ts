// @vitest-environment node
// T6: the CSV passes through byte for byte, with only allowlisted headers.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { GET as exportLeads } from "@/app/api/bff/leads/export/route";
import { GET as listLeads } from "@/app/api/bff/leads/route";
import { browserRequest, mockUpstream, stubServerEnv, upstreamJson } from "../support/bff";

const csv = new Uint8Array([0xef, 0xbb, 0xbf, ...new TextEncoder().encode("lead_id,domain\r\n1,a.com\r\n")]);

describe("T6 export passthrough", () => {
  beforeEach(() => {
    stubServerEnv();
    vi.spyOn(console, "info").mockImplementation(() => {});
  });

  it("keeps bytes and export headers and drops everything else", async () => {
    mockUpstream(
      () =>
        new Response(csv, {
          headers: {
            "content-type": "text/csv; charset=utf-8",
            "content-disposition": 'attachment; filename="leads-1.csv"',
            "x-export-rows": "1",
            "x-export-truncated": "true",
            "set-cookie": "a=b",
            server: "uvicorn",
            "x-internal": "1",
          },
        }),
    );

    const response = await exportLeads(browserRequest("/api/bff/leads/export?status=QUALIFIED"));

    expect(new Uint8Array(await response.arrayBuffer())).toEqual(csv);
    expect(Object.fromEntries(response.headers)).toEqual({
      "cache-control": "no-store",
      "content-type": "text/csv; charset=utf-8",
      "content-disposition": 'attachment; filename="leads-1.csv"',
      "x-export-rows": "1",
      "x-export-truncated": "true",
    });
  });

  it("allows 60 s for export and 10 s otherwise", async () => {
    const timeouts = vi.spyOn(AbortSignal, "timeout");
    mockUpstream(() => upstreamJson({}));

    await exportLeads(browserRequest("/x"));
    await listLeads(browserRequest("/x"));

    expect(timeouts.mock.calls.map((call) => call[0])).toEqual([60_000, 10_000]);
  });
});
