// R25: the Hunter search meter counts credits, and the label says so.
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
    expect(screen.getByText("Hunter verifications")).toBeInTheDocument();
    expect(screen.queryByText("Hunter searches")).not.toBeInTheDocument();
  });
});
