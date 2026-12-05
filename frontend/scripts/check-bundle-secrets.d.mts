export interface Finding {
  file: string;
  needle: string;
}
export interface ScanResult {
  scanned: number;
  findings: Finding[];
}
export const CLIENT_MARKERS: readonly string[];
export function createCanaryEnv(): Record<string, string>;
export function listFiles(directory: string, skip?: ReadonlySet<string>): string[];
export function scanDirectory(
  directory: string,
  needles: readonly string[],
  skip?: ReadonlySet<string>,
): ScanResult;
export function checkBuild(buildDirectory: string, canaries: readonly string[]): ScanResult;
