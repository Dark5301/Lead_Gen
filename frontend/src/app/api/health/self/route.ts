export const dynamic = "force-dynamic";

/** Unauthenticated container healthcheck. Says nothing but "the server is up". */
export function GET(): Response {
  return Response.json({ status: "ok" }, { headers: { "cache-control": "no-store" } });
}
