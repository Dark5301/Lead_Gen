import "server-only";
import { z } from "zod";

const DEFAULT_ORIGINS = "http://127.0.0.1:3000,http://localhost:3000";

function isHttpUrl(value: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:";
  } catch {
    return false;
  }
}

function isOrigin(value: string): boolean {
  return isHttpUrl(value) && new URL(value).origin === value;
}

const envSchema = z.object({
  LEADGEN_API_URL: z
    .string()
    .default("http://api:8000")
    .refine(isHttpUrl, "must be an http(s) URL")
    .transform((value) => value.replace(/\/+$/, "")),
  LEADGEN_API_KEY: z.string().min(32),
  UI_BASIC_AUTH_USER: z
    .string()
    .min(3)
    .max(64)
    .refine((value) => !value.includes(":"), "must not contain a colon"),
  UI_BASIC_AUTH_PASSWORD: z.string().min(24),
  UI_ALLOWED_ORIGINS: z
    .string()
    .default(DEFAULT_ORIGINS)
    .transform((value) =>
      value
        .split(",")
        .map((origin) => origin.trim())
        .filter(Boolean),
    )
    .pipe(z.array(z.string().refine(isOrigin, "must be a bare origin")).min(1)),
});

export interface ServerConfig {
  readonly apiUrl: string;
  readonly apiKey: string;
  readonly basicAuthUser: string;
  readonly basicAuthPassword: string;
  readonly allowedOrigins: readonly string[];
}

export class ServerConfigError extends Error {
  constructor(readonly fields: readonly string[]) {
    // Names only: a value must never reach a log.
    super(`invalid server environment: ${fields.join(", ")}`);
    this.name = "ServerConfigError";
  }
}

export function parseServerEnv(env: Record<string, string | undefined>): ServerConfig {
  const parsed = envSchema.safeParse(env);
  if (!parsed.success) {
    const fields = parsed.error.issues.map((issue) => String(issue.path[0] ?? "environment"));
    throw new ServerConfigError([...new Set(fields)]);
  }
  return {
    apiUrl: parsed.data.LEADGEN_API_URL,
    apiKey: parsed.data.LEADGEN_API_KEY,
    basicAuthUser: parsed.data.UI_BASIC_AUTH_USER,
    basicAuthPassword: parsed.data.UI_BASIC_AUTH_PASSWORD,
    allowedOrigins: parsed.data.UI_ALLOWED_ORIGINS,
  };
}

let cached: ServerConfig | undefined;

export function getServerConfig(): ServerConfig {
  cached ??= parseServerEnv(process.env);
  return cached;
}

export function resetServerConfigForTests(): void {
  cached = undefined;
}

/** For startup: a bad environment stops the process before it serves anything. */
export function validateServerConfigOrExit(): void {
  try {
    getServerConfig();
  } catch (error) {
    // ServerConfigError names the fields and never their values.
    console.error(error instanceof Error ? error.message : "invalid server environment");
    process.exit(1);
  }
}
