/** Refuse to serve with a bad environment instead of failing on first request. */
export async function register(): Promise<void> {
  // A positive check lets the bundler drop the Node-only code from other runtimes.
  if (process.env.NEXT_RUNTIME === "nodejs") {
    const { validateServerConfigOrExit } = await import("@/lib/server/config");
    validateServerConfigOrExit();
  }
}
