// T8: seed list parsing.
import { describe, expect, it } from "vitest";
import { parseSeeds } from "@/lib/seed-parse";

describe("T8 parseSeeds", () => {
  it("splits on newlines, commas and whitespace", () => {
    expect(parseSeeds("a.com\nb.com, c.com\td.com  e.com,,\r\n").entries).toEqual([
      "a.com",
      "b.com",
      "c.com",
      "d.com",
      "e.com",
    ]);
  });

  it("dedupes across case, scheme, www, port, path and trailing slash or dot", () => {
    const parsed = parseSeeds(
      "Acme.com https://www.acme.com/ http://ACME.com acme.com/about acme.com:8080 acme.com. beta.acme.com",
    );

    // The API counts a host once, so the form does too (LG-015).
    expect(parsed.entries).toEqual(["Acme.com", "beta.acme.com"]);
    expect(parsed.duplicates).toBe(5);
  });

  it("previews eight chips and counts the rest", () => {
    const parsed = parseSeeds(Array.from({ length: 11 }, (_, i) => `d${i}.com`).join(" "));

    expect(parsed.preview).toHaveLength(8);
    expect(parsed.hidden).toBe(3);
  });

  it.each([
    [20, false],
    [21, true],
  ])("flags %i entries over the run limit: %s", (size, over) => {
    const parsed = parseSeeds(Array.from({ length: size }, (_, i) => `d${i}.com`).join("\n"));

    expect(parsed.overLimit).toBe(over);
  });

  it("counts entries too long for the API instead of dropping them silently", () => {
    expect(parseSeeds(`${"a".repeat(2049)} ok.com`)).toMatchObject({ tooLong: 1, entries: ["ok.com"] });
  });

  it("handles empty input", () => {
    expect(parseSeeds("  \n , ")).toMatchObject({ entries: [], hidden: 0, overLimit: false });
  });
});
