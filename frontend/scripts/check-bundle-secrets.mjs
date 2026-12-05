#!/usr/bin/env node
/**
 * Prove that no server secret reaches the build output.
 *
 * Builds the app with random canary values in every secret variable, then fails
 * if a canary appears anywhere in .next, or if a browser chunk so much as names
 * a server-side variable. Pass --no-build to scan an existing build for names.
 */
import { spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const CLIENT_MARKERS = [
  "LEADGEN_API_KEY",
  "LEADGEN_API_URL",
  "UI_BASIC_AUTH",
  "UI_ALLOWED_ORIGINS",
  "NEXT_PUBLIC_",
  "X-API-Key",
];

export function createCanaryEnv() {
  const canary = () => `canary-${randomBytes(18).toString("hex")}`;
  return {
    LEADGEN_API_KEY: canary(),
    LEADGEN_API_URL: `http://${canary()}.invalid:8000`,
    UI_BASIC_AUTH_USER: canary(),
    UI_BASIC_AUTH_PASSWORD: canary(),
  };
}

export function listFiles(directory, skip = new Set()) {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    if (skip.has(entry.name)) return [];
    const path = join(directory, entry.name);
    if (entry.isDirectory()) return listFiles(path, skip);
    return entry.isFile() ? [path] : [];
  });
}

/** Every (file, needle) pair found. Matching ignores case. */
export function scanDirectory(directory, needles, skip) {
  const files = listFiles(directory, skip);
  const wanted = needles.map((needle) => [needle, needle.toLowerCase()]);
  const findings = [];
  for (const file of files) {
    const text = readFileSync(file).toString("latin1").toLowerCase();
    for (const [needle, lowered] of wanted) {
      if (text.includes(lowered)) findings.push({ file: relative(directory, file), needle });
    }
  }
  return { scanned: files.length, findings };
}

export function checkBuild(buildDirectory, canaries) {
  const client = join(buildDirectory, "static");
  if (!existsSync(client)) throw new Error(`no client bundle at ${client}; run the build first`);
  const browser = scanDirectory(client, [...CLIENT_MARKERS, ...canaries]);
  if (browser.scanned === 0) throw new Error("the client bundle is empty");
  const findings = browser.findings.map((finding) => ({ ...finding, file: `static/${finding.file}` }));
  if (canaries.length > 0) {
    // Server output may name the variables, but must never hold their values.
    findings.push(...scanDirectory(buildDirectory, canaries, new Set(["cache", "static"])).findings);
  }
  return { scanned: browser.scanned, findings };
}

function main(argv) {
  const root = join(dirname(fileURLToPath(import.meta.url)), "..");
  let canaries = [];
  if (!argv.includes("--no-build")) {
    const env = createCanaryEnv();
    canaries = Object.values(env);
    const next = join(root, "node_modules", "next", "dist", "bin", "next");
    const build = spawnSync(process.execPath, [next, "build"], {
      cwd: root,
      env: { ...process.env, ...env, NEXT_TELEMETRY_DISABLED: "1" },
      stdio: "inherit",
    });
    if (build.status !== 0) {
      console.error("check:bundle: the canary build failed");
      return 1;
    }
  }
  const { scanned, findings } = checkBuild(join(root, ".next"), canaries);
  if (findings.length > 0) {
    for (const finding of findings) {
      const label = finding.needle.startsWith("canary-") || finding.needle.includes("//canary-")
        ? "a secret value"
        : finding.needle;
      console.error(`check:bundle: ${finding.file} contains ${label}`);
    }
    return 1;
  }
  console.log(`check:bundle: ${scanned} client files clean`);
  return 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = main(process.argv.slice(2));
}
