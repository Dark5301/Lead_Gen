// @vitest-environment node
// T11: the bundle scanner finds a planted canary and passes a clean build.
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { checkBuild, createCanaryEnv } from "../../scripts/check-bundle-secrets.mjs";

describe("T11 check-bundle-secrets", () => {
  let build: string;
  const canaries = Object.values(createCanaryEnv());
  const secret = canaries[0] ?? "";

  const write = (path: string, text: string) => writeFileSync(join(build, path), text);

  beforeEach(() => {
    build = mkdtempSync(join(tmpdir(), "bundle-"));
    for (const directory of ["static/chunks", "server", "cache"]) {
      mkdirSync(join(build, directory), { recursive: true });
    }
    write("static/chunks/app.js", "console.log('ok')");
    write("server/config.js", "process.env.LEADGEN_API_KEY");
  });

  afterEach(() => rmSync(build, { recursive: true, force: true }));

  it("passes a clean build, where server code may name variables", () => {
    expect(checkBuild(build, canaries).findings).toEqual([]);
  });

  it.each(["static/chunks/leak.js", "server/leak.html"])("finds a secret value in %s", (path) => {
    write(path, `const a = "${secret}"`);

    expect(checkBuild(build, canaries).findings).toEqual([{ file: path, needle: secret }]);
  });

  it.each(["LEADGEN_API_KEY", "x-api-key", ["NEXT", "PUBLIC", "TOKEN"].join("_")])("finds %s in a browser chunk", (text) => {
    write("static/chunks/leak.js", text);

    expect(checkBuild(build, []).findings).toHaveLength(1);
  });

  it("refuses to pass when there is nothing to scan", () => {
    rmSync(join(build, "static"), { recursive: true });

    expect(() => checkBuild(build, canaries)).toThrow(/no client bundle/);
  });
});
