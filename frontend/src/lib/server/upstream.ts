import "server-only";
import { getServerConfig } from "./config";

export const UUID_PATTERN = /^[0-9a-f-]{36}$/i;
export const DEFAULT_TIMEOUT_MS = 10_000;
export const EXPORT_TIMEOUT_MS = 60_000;
const MAX_DETAIL_CHARS = 200;
const MAX_FIELD_ERRORS = 50;

const FORWARDED_RESPONSE_HEADERS = [
  "content-type",
  "retry-after",
  "content-disposition",
  "x-export-rows",
  "x-export-truncated",
] as const;

/** Every upstream path the BFF can reach. Nothing else is ever requested. */
export type UpstreamTemplate =
  | "/healthz"
  | "/readyz"
  | "/v1/meta"
  | "/v1/runs"
  | "/v1/runs/{run_id}"
  | "/v1/leads"
  | "/v1/leads/search"
  | "/v1/leads/export"
  | "/v1/leads/{lead_id}/detail"
  | "/v1/leads/{lead_id}/research-again"
  | "/v1/research-again"
  | "/v1/leads/{lead_id}/contacts"
  | "/v1/leads/{lead_id}/contacts/request"
  | "/v1/leads/{lead_id}/contacts/{contact_id}"
  | "/v1/leads/{lead_id}/contacts/site/{item_id}";

/** Fill a template with UUIDs only. Returns null if any value is not a UUID. */
export function buildPath(
  template: UpstreamTemplate,
  params: Readonly<Record<string, string>> = {},
): string | null {
  let valid = true;
  const path = template.replace(/\{(\w+)\}/g, (_match, name: string) => {
    const value = params[name];
    if (value === undefined || !UUID_PATTERN.test(value)) {
      valid = false;
      return "";
    }
    return value;
  });
  return valid ? path : null;
}

export function jsonResponse(
  body: unknown,
  status: number,
  extra: Readonly<Record<string, string>> = {},
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...extra, "content-type": "application/json", "cache-control": "no-store" },
  });
}

export interface CallOptions {
  readonly method?: "GET" | "POST" | "DELETE";
  readonly path: string;
  readonly query?: URLSearchParams;
  readonly body?: string;
  readonly timeoutMs?: number;
}

/**
 * The only function that talks to the API. Headers are built from scratch, so
 * nothing the browser sent (cookies, authorization, keys) can travel upstream.
 */
export async function callUpstream(options: CallOptions): Promise<Response> {
  const config = getServerConfig();
  const query = options.query?.toString();
  const url = `${config.apiUrl}${options.path}${query ? `?${query}` : ""}`;
  const headers: Record<string, string> = {
    "X-API-Key": config.apiKey,
    Accept: options.path === "/v1/leads/export" ? "text/csv, application/json" : "application/json",
    "X-Request-ID": crypto.randomUUID(),
  };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  return fetch(url, {
    method: options.method ?? "GET",
    headers,
    body: options.body,
    cache: "no-store",
    redirect: "manual",
    signal: AbortSignal.timeout(options.timeoutMs ?? DEFAULT_TIMEOUT_MS),
  });
}

export function isTimeout(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    "name" in error &&
    (error.name === "TimeoutError" || error.name === "AbortError")
  );
}

function transportFailure(error: unknown): Response {
  return isTimeout(error)
    ? jsonResponse({ detail: "api timeout" }, 504)
    : jsonResponse({ detail: "api unreachable" }, 502);
}

function asRecord(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null ? (value as Record<string, unknown>) : {};
}

function parseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function shortDetail(body: unknown, fallback: string): string {
  const detail = asRecord(body).detail;
  return typeof detail === "string" && detail ? detail.slice(0, MAX_DETAIL_CHARS) : fallback;
}

/** Keep where and why a field failed; drop the submitted value. */
function sanitizeFields(errors: readonly unknown[]) {
  return errors.slice(0, MAX_FIELD_ERRORS).map((entry) => {
    const record = asRecord(entry);
    const loc = Array.isArray(record.loc)
      ? record.loc.filter((part) => typeof part === "string" || typeof part === "number")
      : [];
    const msg = typeof record.msg === "string" ? record.msg.slice(0, MAX_DETAIL_CHARS) : "invalid";
    return { loc, msg };
  });
}

function mapError(status: number, text: string, headers: Record<string, string>): Response {
  const body = parseJson(text);
  const retry: Record<string, string> = {};
  if (headers["retry-after"]) retry["retry-after"] = headers["retry-after"];

  if (status === 401) return jsonResponse({ detail: "api key rejected" }, 502);
  if (status === 422) {
    const record = asRecord(body);
    if (record.detail === "no valid seed domains" && Array.isArray(record.rejected_inputs)) {
      return jsonResponse(
        {
          detail: record.detail,
          rejected_inputs: record.rejected_inputs.filter((item) => typeof item === "string"),
        },
        422,
      );
    }
    if (
      record.detail === "too many seed domains" &&
      Number.isSafeInteger(record.count) &&
      Number.isSafeInteger(record.limit)
    ) {
      const count = record.count as number;
      const limit = record.limit as number;
      return jsonResponse(
        {
          detail: `Too many domains: ${count} after removing duplicates; the limit is ${limit} per run.`,
          count,
          limit,
        },
        422,
      );
    }
    if (Array.isArray(record.detail)) {
      return jsonResponse({ detail: "validation error", fields: sanitizeFields(record.detail) }, 422);
    }
    return jsonResponse({ detail: "validation error", fields: [] }, 422);
  }
  if (status >= 500) return jsonResponse({ detail: shortDetail(body, "api error") }, status, retry);
  if (status >= 400) {
    return jsonResponse({ detail: shortDetail(body, "request failed") }, status, retry);
  }
  // Redirects are never followed, and the API is not expected to send one.
  return jsonResponse({ detail: "unexpected api response" }, 502);
}

export interface ForwardOptions extends CallOptions {
  /** Contact routes: a successful upstream answer must itself forbid caching. */
  readonly requireNoStore?: boolean;
}

/** Call the API and translate its answer into the only shapes the browser sees. */
export async function forward(options: ForwardOptions): Promise<Response> {
  let upstream: Response;
  let payload: ArrayBuffer;
  try {
    upstream = await callUpstream(options);
    payload = await upstream.arrayBuffer();
  } catch (error) {
    return transportFailure(error);
  }

  const headers: Record<string, string> = {};
  for (const name of FORWARDED_RESPONSE_HEADERS) {
    const value = upstream.headers.get(name);
    if (value !== null) headers[name] = value;
  }

  if (!upstream.ok) return mapError(upstream.status, new TextDecoder().decode(payload), headers);

  if (options.requireNoStore && !upstream.headers.get("cache-control")?.includes("no-store")) {
    return jsonResponse({ detail: "api cache policy violation" }, 502);
  }

  headers["cache-control"] = "no-store";
  const empty = upstream.status === 204 || upstream.status === 205;
  return new Response(empty ? null : payload, { status: upstream.status, headers });
}
