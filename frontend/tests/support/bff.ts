import { vi } from "vitest";
import { resetServerConfigForTests } from "@/lib/server/config";

export const API_KEY = "k".repeat(40);
export const LEAD_ID = "11111111-1111-4111-8111-111111111111";
export const CONTACT_ID = "22222222-2222-4222-8222-222222222222";
export const RUN_ID = "33333333-3333-4333-8333-333333333333";
export const ORIGIN = "http://127.0.0.1:3000";

export function stubServerEnv(): void {
  vi.stubEnv("LEADGEN_API_URL", "http://api.test:8000");
  vi.stubEnv("LEADGEN_API_KEY", API_KEY);
  vi.stubEnv("UI_BASIC_AUTH_USER", "operator");
  vi.stubEnv("UI_BASIC_AUTH_PASSWORD", "p".repeat(32));
  vi.stubEnv("UI_ALLOWED_ORIGINS", `${ORIGIN},http://localhost:3000`);
  resetServerConfigForTests();
}

export function upstreamJson(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

export function mockUpstream(respond: () => Response | Promise<Response>) {
  const mock = vi.fn<typeof fetch>(async () => respond());
  vi.stubGlobal("fetch", mock);
  return mock;
}

export function browserRequest(path: string, init: RequestInit = {}) {
  return new Request(`${ORIGIN}${path}`, init);
}

export const csrfHeaders = {
  "x-leadgen-csrf": "1",
  origin: ORIGIN,
  "sec-fetch-site": "same-origin",
};

export const params = <T extends Record<string, string>>(value: T) => ({
  params: Promise.resolve(value),
});
