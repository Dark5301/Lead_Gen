import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { NextResponse, type NextRequest } from "next/server";

const HEALTH_PATH = "/api/health/self";
const CHALLENGE = 'Basic realm="leadgen", charset="UTF-8"';

/** Compare digests, so the time taken does not depend on where strings differ. */
export function safeEqual(given: string, expected: string): boolean {
  const left = createHash("sha256").update(given, "utf8").digest();
  const right = createHash("sha256").update(expected, "utf8").digest();
  return timingSafeEqual(left, right);
}

export function isAuthorized(header: string | null, user: string, password: string): boolean {
  // Unset credentials fail closed.
  if (!user || !password || header === null) return false;
  const match = /^Basic ([A-Za-z0-9+/]+={0,2})$/i.exec(header);
  if (!match?.[1]) return false;
  const decoded = Buffer.from(match[1], "base64").toString("utf8");
  const separator = decoded.indexOf(":");
  if (separator < 0) return false;
  const userOk = safeEqual(decoded.slice(0, separator), user);
  const passwordOk = safeEqual(decoded.slice(separator + 1), password);
  // Both comparisons have already run; neither short-circuits the other.
  return userOk && passwordOk;
}

export function buildCsp(nonce: string, development: boolean): string {
  const scriptSrc = `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${
    development ? " 'unsafe-eval'" : ""
  }`;
  return [
    "default-src 'self'",
    scriptSrc,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    "connect-src 'self'",
    "frame-ancestors 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "object-src 'none'",
  ].join("; ");
}

export function proxy(request: NextRequest): NextResponse {
  if (request.nextUrl.pathname === HEALTH_PATH) return NextResponse.next();

  const nonce = randomBytes(16).toString("base64");
  const csp = buildCsp(nonce, process.env.NODE_ENV === "development");

  const authorized = isAuthorized(
    request.headers.get("authorization"),
    process.env.UI_BASIC_AUTH_USER ?? "",
    process.env.UI_BASIC_AUTH_PASSWORD ?? "",
  );
  if (!authorized) {
    return new NextResponse("Authentication required", {
      status: 401,
      headers: {
        "WWW-Authenticate": CHALLENGE,
        "Content-Security-Policy": csp,
        "Cache-Control": "no-store",
      },
    });
  }

  // Next.js reads the nonce for its own scripts from the request's CSP header.
  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("content-security-policy", csp);
  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}
