// @vitest-environment node
// T7: every path but the healthcheck needs the password, compared in constant time.
import { NextRequest } from "next/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as proxyModule from "@/proxy";

const spy = vi.hoisted(() => ({ calls: 0 }));

vi.mock("node:crypto", async (importOriginal) => {
  const original = await importOriginal<typeof import("node:crypto")>();
  return {
    ...original,
    timingSafeEqual: (a: NodeJS.ArrayBufferView, b: NodeJS.ArrayBufferView) => {
      spy.calls += 1;
      return original.timingSafeEqual(a, b);
    },
  };
});

const { proxy, safeEqual, buildCsp } = proxyModule;
const PASSWORD = "correct-horse-battery-staple:with-colon";

const basic = (user: string, password: string) =>
  `Basic ${Buffer.from(`${user}:${password}`).toString("base64")}`;

function call(path: string, authorization?: string) {
  const headers: Record<string, string> = { "x-nonce": "attacker" };
  if (authorization) headers.authorization = authorization;
  return proxy(new NextRequest(`http://127.0.0.1:3000${path}`, { headers }));
}

const nonceOf = (csp: string | null) => /'nonce-([^']+)'/.exec(csp ?? "")?.[1];

describe("T7 proxy", () => {
  beforeEach(() => {
    vi.stubEnv("UI_BASIC_AUTH_USER", "operator");
    vi.stubEnv("UI_BASIC_AUTH_PASSWORD", PASSWORD);
    spy.calls = 0;
  });

  it.each(["/", "/runs", "/api/bff/leads", "/_next/static/chunk.js", "/api/health/self/x"])(
    "challenges %s without credentials",
    (path) => {
      const response = call(path);

      expect(response.status).toBe(401);
      expect(response.headers.get("www-authenticate")).toBe('Basic realm="leadgen", charset="UTF-8"');
    },
  );

  it("runs on every path: no matcher narrows it", () => {
    expect(proxyModule).not.toHaveProperty("config");
  });

  it.each([
    basic("operator", "wrong"),
    basic("intruder", PASSWORD),
    basic("operator", PASSWORD.slice(0, -1)),
    `Bearer ${PASSWORD}`,
    "Basic !!!!",
    `Basic ${Buffer.from("no-separator").toString("base64")}`,
  ])("refuses bad credentials (%#)", (authorization) => {
    expect(call("/runs", authorization).status).toBe(401);
  });

  it("lets the right credentials through, colon in password included", () => {
    expect(call("/runs", basic("operator", PASSWORD)).status).toBe(200);
  });

  it("compares both parts even when the first is wrong", () => {
    call("/runs", basic("intruder", "wrong"));

    expect(spy.calls).toBe(2);
  });

  it("compares strings of different lengths without throwing", () => {
    expect(safeEqual("a", "a".repeat(500))).toBe(false);
    expect(safeEqual("same", "same")).toBe(true);
  });

  it("fails closed when no password is configured", () => {
    vi.stubEnv("UI_BASIC_AUTH_PASSWORD", "");

    expect(call("/runs", basic("operator", "")).status).toBe(401);
  });

  it("leaves the healthcheck open", () => {
    expect(call("/api/health/self").status).toBe(200);
  });

  it("issues a fresh nonce per request and hands it to rendering", () => {
    const first = call("/runs", basic("operator", PASSWORD));
    const second = call("/runs", basic("operator", PASSWORD));
    const nonce = nonceOf(first.headers.get("content-security-policy"));

    expect(nonce).toBeTruthy();
    expect(nonce).not.toBe(nonceOf(second.headers.get("content-security-policy")));
    expect(first.headers.get("x-middleware-request-x-nonce")).toBe(nonce);
  });

  it("writes the exact policy, with eval only in development", () => {
    expect(buildCsp("N", false)).toBe(
      "default-src 'self'; script-src 'self' 'nonce-N' 'strict-dynamic'; style-src 'self' 'unsafe-inline'; " +
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; " +
        "base-uri 'none'; form-action 'self'; object-src 'none'",
    );
    expect(buildCsp("N", true)).toContain("'strict-dynamic' 'unsafe-eval';");
  });
});
