/** Browser-side access to the BFF. Nothing here ever logs a request or a body. */
import { z } from "zod";

export type BffPath = `/api/bff/${string}`;

export interface FieldError {
  readonly loc: readonly (string | number)[];
  readonly msg: string;
}

const errorBodySchema = z.object({
  detail: z.string(),
  fields: z.array(z.object({ loc: z.array(z.union([z.string(), z.number()])), msg: z.string() })).optional(),
  rejected_inputs: z.array(z.string()).optional(),
});

export class ApiError extends Error {
  readonly status: number;
  readonly fields: readonly FieldError[];
  readonly rejectedInputs: readonly string[];

  constructor(
    status: number,
    detail: string,
    fields: readonly FieldError[] = [],
    rejectedInputs: readonly string[] = [],
  ) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.fields = fields;
    this.rejectedInputs = rejectedInputs;
  }
}

export interface RequestOptions {
  readonly method?: "GET" | "POST" | "DELETE";
  readonly json?: unknown;
  readonly signal?: AbortSignal;
}

async function send(path: BffPath, options: RequestOptions): Promise<Response> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = {};
  if (method !== "GET") headers["X-LeadGen-CSRF"] = "1";
  if (options.json !== undefined) headers["Content-Type"] = "application/json";
  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: options.json === undefined ? undefined : JSON.stringify(options.json),
      cache: "no-store",
      credentials: "same-origin",
      signal: options.signal,
    });
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new ApiError(0, "interface server unreachable");
  }
  if (response.ok) return response;
  const parsed = errorBodySchema.safeParse(await response.json().catch(() => null));
  if (!parsed.success) throw new ApiError(response.status, "request failed");
  throw new ApiError(response.status, parsed.data.detail, parsed.data.fields, parsed.data.rejected_inputs);
}

export async function apiFetch<S extends z.ZodType>(
  path: BffPath,
  schema: S,
  options: RequestOptions = {},
): Promise<z.output<S>> {
  const response = await send(path, options);
  const parsed = schema.safeParse(await response.json().catch(() => null));
  // The zod error is discarded: it can quote values, and values can be personal.
  if (!parsed.success) throw new ApiError(502, "unexpected response from the api");
  return parsed.data;
}

export async function apiDelete(path: BffPath): Promise<void> {
  await send(path, { method: "DELETE" });
}

export interface CsvDownload {
  readonly blob: Blob;
  readonly filename: string;
  readonly rows: number | null;
  readonly truncated: boolean;
}

export async function fetchCsv(path: BffPath): Promise<CsvDownload> {
  const response = await send(path, {});
  const disposition = response.headers.get("content-disposition") ?? "";
  const filename = /filename="([A-Za-z0-9._-]+)"/.exec(disposition)?.[1] ?? "leads.csv";
  const rows = response.headers.get("x-export-rows");
  return {
    blob: await response.blob(),
    filename,
    rows: rows === null ? null : Number(rows),
    truncated: response.headers.get("x-export-truncated") === "true",
  };
}

export function withQuery(
  path: BffPath,
  params: Readonly<Record<string, string | number | null | undefined>>,
): BffPath {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== "") query.set(key, String(value));
  }
  const text = query.toString();
  return text ? `${path}?${text}` : path;
}
