// R25, LG-020: the budgets are in the units they are paid in.
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { HealthStrip } from "@/components/shell/health-strip";
import type { SystemStatus } from "@/lib/api/schemas";
import { systemStatus } from "./fixtures";
import { json, mockBff, renderWithClient } from "./harness";

const RESETS = "2026-12-08T00:00:00Z";

function withBudgets(): SystemStatus {
  const base = systemStatus(true);
  return {
    ...base,
    meta: {
      ...base.meta!,
      budgets: [
        { meter: "hunter_search", used: 4, cap: 100, halted: false, resets_at: RESETS },
        { meter: "hunter_verify", used: 1, cap: 300, halted: false, resets_at: RESETS },
        { meter: "tavily", used: 62, cap: 150, halted: false, resets_at: RESETS },
        { meter: "llm", used: 12, cap: null, halted: false, resets_at: RESETS },
      ],
      llm_spend: [
        { model: "gemini-4-neon", input_tokens: 1_000, output_tokens: 1_000, dollars: 0.018 },
        { model: "gemini-helium", input_tokens: 100, output_tokens: 100, dollars: 0.0009 },
        { model: "gpt-9", input_tokens: 5, output_tokens: 5, dollars: null },
      ],
      balances: [
        { service: "tavily", known: true, credits_left: 812 },
        { service: "hunter", known: false, credits_left: null },
      ],
    },
  };
}

describe("health strip budgets", () => {
  it("labels the Hunter search meter as credits", async () => {
    mockBff(() => json(withBudgets()));
    renderWithClient(<HealthStrip />);

    await userEvent.click(await screen.findByRole("button", { name: /Budgets/ }));

    expect(await screen.findByText("Hunter search credits")).toBeInTheDocument();
    expect(screen.queryByText("Hunter searches")).not.toBeInTheDocument();
  });

  it("shows every meter, the cost of each model and what is left this month", async () => {
    mockBff(() => json(withBudgets()));
    renderWithClient(<HealthStrip />);

    await userEvent.click(await screen.findByRole("button", { name: /Budgets/ }));
    await screen.findByText("Tavily credits");
    const lines = screen.getAllByRole("listitem").map((item) => item.textContent);

    expect(lines).toEqual([
      "Hunter search credits4 / 100",
      // One verification is half a credit.
      "Hunter verification credits0.5 / 150",
      "Tavily credits62 / 150",
      "AI model requests12 / ∞",
      "Cost of gemini-4-neonabout $0.02",
      "Cost of gemini-heliumunder $0.01",
      "Cost of gpt-9price not known",
      "Tavily812 credits",
      "Hunterunknown",
    ]);
  });

  it("still shows the balances when the daily budgets cannot be read", async () => {
    const down = withBudgets();
    mockBff(() => json({ ...down, meta: { ...down.meta!, budgets: null, llm_spend: null } }));
    renderWithClient(<HealthStrip />);

    await userEvent.click(await screen.findByRole("button", { name: /Budgets/ }));

    expect(await screen.findByText("Budgets are not available.")).toBeInTheDocument();
    expect(screen.getByText("812 credits")).toBeInTheDocument();
  });
});
