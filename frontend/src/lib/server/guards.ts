import "server-only";
import { CONTACT_STATUSES, LEAD_STATUSES, RUN_STATUSES } from "@/lib/status";
import { getServerConfig } from "./config";
import { UUID_PATTERN, isTimeout, jsonResponse } from "./upstream";

export const MAX_BODY_BYTES = 1024 * 1024;
export const CSRF_HEADER = "x-leadgen-csrf";

export type Rule =
  | { readonly kind: "enum"; readonly values: readonly string[] }
  | { readonly kind: "int"; readonly min: number; readonly max: number }
  | { readonly kind: "text"; readonly min: number; readonly max: number }
  | { readonly kind: "cursor" }
  | { readonly kind: "uuid" };

export type RuleSet = Readonly<Record<string, Rule>>;

const score: Rule = { kind: "int", min: 1, max: 10 };
const pageLimit: Rule = { kind: "int", min: 1, max: 100 };
const leadFilters = {
  status: { kind: "enum", values: LEAD_STATUSES },
  min_score: score,
  run_id: { kind: "uuid" },
  contacts_status: { kind: "enum", values: CONTACT_STATUSES },
} as const satisfies RuleSet;

export const QUERY_RULES = {
  runs: { status: { kind: "enum", values: RUN_STATUSES }, limit: pageLimit, cursor: { kind: "cursor" } },
  leads: { ...leadFilters, limit: pageLimit, cursor: { kind: "cursor" } },
  search: { q: { kind: "text", min: 3, max: 500 }, limit: { kind: "int", min: 1, max: 50 }, min_score: score },
  export: leadFilters,
} as const satisfies Record<string, RuleSet>;

function checkValue(rule: Rule, value: string): string | null {
  switch (rule.kind) {
    case "enum":
      return rule.values.includes(value) ? value : null;
    case "int": {
      if (!/^\d{1,6}$/.test(value)) return null;
      const number = Number(value);
      return number >= rule.min && number <= rule.max ? String(number) : null;
    }
    case "text": {
      const text = value.trim();
      const length = [...text].length;
      return length >= rule.min && length <= rule.max ? text : null;
    }
    case "cursor":
      return /^[A-Za-z0-9_-]{1,200}$/.test(value) ? value : null;
    case "uuid":
      return UUID_PATTERN.test(value) ? value : null;
  }
}

/** Keep only allowlisted parameters. Null means one of them was invalid. */
export function filterQuery(
  input: URLSearchParams,
  rules: RuleSet,
  required: readonly string[] = [],
): URLSearchParams | null {
  const output = new URLSearchParams();
  for (const [name, rule] of Object.entries(rules)) {
    const values = input.getAll(name);
    if (values.length === 0) continue;
    if (values.length > 1) return null;
    const checked = checkValue(rule, values[0] ?? "");
    if (checked === null) return null;
    output.set(name, checked);
  }
  return required.every((name) => output.has(name)) ? output : null;
}

export const invalidQuery = (): Response => jsonResponse({ detail: "invalid query" }, 400);
export const invalidId = (): Response => jsonResponse({ detail: "invalid id" }, 400);

export function passesCsrf(request: Request, allowedOrigins: readonly string[]): boolean {
  if (request.headers.get(CSRF_HEADER) !== "1") return false;
  const site = request.headers.get("sec-fetch-site");
  if (site !== null && site !== "same-origin") return false;
  const origin = request.headers.get("origin");
  return origin === null || allowedOrigins.includes(origin);
}

export type BodyResult = { readonly ok: true; readonly body: string } | { readonly ok: false };

/** Read a request body, giving up as soon as it passes the cap. */
export async function readBody(request: Request, maxBytes = MAX_BODY_BYTES): Promise<BodyResult> {
  const declared = Number(request.headers.get("content-length") ?? "0");
  if (declared > maxBytes) return { ok: false };
  if (request.body === null) return { ok: true, body: "" };

  const reader = request.body.getReader();
  const decoder = new TextDecoder();
  let received = 0;
  let body = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    received += value.byteLength;
    if (received > maxBytes) {
      await reader.cancel();
      return { ok: false };
    }
    body += decoder.decode(value, { stream: true });
  }
  return { ok: true, body: body + decoder.decode() };
}

/**
 * Wrap a route handler: CSRF on state changes, a fixed error shape, and one log
 * line holding only the method, route template, status and duration.
 */
export async function handle(
  request: Request,
  route: string,
  run: () => Promise<Response>,
): Promise<Response> {
  const started = performance.now();
  const method = request.method.toUpperCase();
  let response: Response;
  try {
    const mutating = method === "POST" || method === "DELETE";
    response =
      mutating && !passesCsrf(request, getServerConfig().allowedOrigins)
        ? jsonResponse({ detail: "csrf" }, 403)
        : await run();
  } catch (error) {
    // The error object is dropped on purpose: it may quote request data.
    response = isTimeout(error)
      ? jsonResponse({ detail: "api timeout" }, 504)
      : jsonResponse({ detail: "internal error" }, 500);
  }
  const duration = Math.round(performance.now() - started);
  console.info(`bff method=${method} route=${route} status=${response.status} ms=${duration}`);
  return response;
}
