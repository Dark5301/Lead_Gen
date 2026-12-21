// LG-017: business type, size, reasons and duplicates in words, never as codes.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ContactsPanel } from "@/components/dossier/contacts-panel";
import { LeadDossier } from "@/components/dossier/lead-dossier";
import { LeadTable } from "@/components/leads/lead-table";
import type { LeadDetail } from "@/lib/api/schemas";
import { reasonText, sizeText } from "@/lib/company";
import { BUSINESS_TYPES, REJECTION_REASONS, SIZE_LABELS } from "@/lib/status";
import { LEAD_ID, contacts, lead, systemStatus } from "./fixtures";
import { json, mockBff, renderWithClient, type Call } from "./harness";

const ORIGINAL_ID = "77777777-7777-4777-8777-777777777777";
const duplicate = { id: ORIGINAL_ID, domain: "epco.co" };
const v5: LeadDetail = {
  ...lead,
  prompt_version: "v5",
  business_type: "distributor",
  size_label: "in_range",
  stated_employees: 120,
  rejection_reasons: [],
};
const size = (
  size_label: LeadDetail["size_label"],
  stated_employees: number | null,
  stated_locations: number | null,
) => ({ size_label, stated_employees, stated_locations });

function serve(detail: LeadDetail, contactsStatus: LeadDetail["contacts_status"] = "FOUND") {
  return mockBff((call: Call) => {
    if (call.url.endsWith("/detail")) return json(detail);
    if (call.url.endsWith("/system")) return json(systemStatus(true));
    if (call.url.endsWith("/contacts")) {
      return json({ ...contacts, items: [], contacts_status: contactsStatus }, call.method === "POST" ? 202 : 200);
    }
    return json({}, 404);
  });
}

const CODES = [...BUSINESS_TYPES, ...SIZE_LABELS, ...REJECTION_REASONS].filter((code) => code.includes("_"));

function expectNoCodes(text: string | null) {
  for (const code of CODES) expect(text).not.toContain(code);
}

describe("LG-017 size in words", () => {
  it.each([
    [size("in_range", 120, null), "120 employees"],
    [size("in_range", 1, null), "1 employee"],
    [size("in_range", 120, 17), "120 employees"],
    [size("larger_than_ideal", 300, 60), "Larger than ideal: 300 employees"],
    [size("too_big", 1200, null), "Too big: 1,200 employees"],
    [size("too_big", null, 60), "Too big: 60 locations"],
    [size("unknown", null, 17), "17 locations, headcount unknown"],
    [size("unknown", null, 1), "1 location, headcount unknown"],
    [size("unknown", null, null), "Size unknown"],
    [size(null, null, null), null],
  ])("%o", (value, text) => {
    expect(sizeText(value)).toBe(text);
  });

  it("has a line without a code for every reason", () => {
    for (const reason of REJECTION_REASONS) {
      const line = reasonText(reason, { ...size("too_big", 1200, null), ai_readiness_score: 4 });
      expect(line.length).toBeGreaterThan(10);
      expectNoCodes(line);
    }
  });
});

describe("LG-017 lead page", () => {
  it("shows the business type and the size with its source", async () => {
    serve({ ...v5, stated_employees_quote: { text: "Our 120 employees", url: "https://acme.com/about" } });
    renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    const company = await screen.findByLabelText("Company");
    expect(within(company).getByText("Distributor")).toBeInTheDocument();
    expect(company).toHaveTextContent("120 employees");
    expect(company).toHaveTextContent("“Our 120 employees”");
    expect(within(company).getByRole("link", { name: "acme.com" })).toHaveAttribute("href", "https://acme.com/about");
    expect(screen.queryByText("Why it was rejected")).not.toBeInTheDocument();
    expect(screen.queryByText(/Possible duplicate/)).not.toBeInTheDocument();
  });

  it("never builds a link from a size source that is not a web address", async () => {
    serve({ ...v5, stated_employees_quote: { text: "120 employees", url: "javascript:alert(1)" } });
    renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    expect(within(await screen.findByLabelText("Company")).queryByRole("link")).not.toBeInTheDocument();
  });

  it("says why a lead was rejected, one line per reason", async () => {
    serve({
      ...v5,
      status: "DISQUALIFIED",
      ai_readiness_score: 4,
      business_type: "automation_vendor",
      size_label: "too_big",
      stated_employees: 1200,
      rejection_reasons: [...REJECTION_REASONS],
    });
    const { container } = renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    const reasons = await screen.findByLabelText("Why it was rejected");
    expect(within(reasons).getAllByRole("listitem")).toHaveLength(REJECTION_REASONS.length);
    expect(within(reasons).getByText("Too big: 1,200 employees")).toBeInTheDocument();
    expect(within(reasons).getByText("Score too low: 4 out of 10")).toBeInTheDocument();
    expectNoCodes(container.textContent);
  });

  it("says nothing about type, size or reasons for an older lead", async () => {
    serve(lead);
    renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    expect(await screen.findByRole("heading", { name: "Acme" })).toBeInTheDocument();
    expect(screen.queryByLabelText("Company")).not.toBeInTheDocument();
    expect(screen.queryByText("Size unknown")).not.toBeInTheDocument();
    expect(screen.queryByText("Why it was rejected")).not.toBeInTheDocument();
  });

  it("links a possible duplicate and explains the skipped search", async () => {
    serve({ ...v5, contacts_status: "NOT_REQUESTED", possible_duplicate_of: duplicate }, "NOT_REQUESTED");
    renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    expect(await screen.findByRole("link", { name: "Possible duplicate of epco.co" })).toHaveAttribute(
      "href",
      `/leads/${ORIGINAL_ID}`,
    );
    expect(await screen.findByText(/skipped to save credits.*epco\.co/)).toBeInTheDocument();
  });
});

describe("LG-017 contacts panel", () => {
  const panel = { leadId: LEAD_ID, leadStatus: "INDEXED", contactsEnabled: true } as const;

  it("still searches a duplicate when the operator asks", async () => {
    const calls = serve(v5, "NOT_REQUESTED");
    renderWithClient(<ContactsPanel {...panel} duplicateOf="epco.co" />);

    await userEvent.click(await screen.findByRole("button", { name: "Find decision-makers" }));

    await waitFor(() => expect(calls.some((call) => call.method === "POST")).toBe(true));
  });

  it("does not mention a skipped search for other leads", async () => {
    serve(v5, "NOT_REQUESTED");
    renderWithClient(<ContactsPanel {...panel} />);

    expect(await screen.findByRole("button", { name: "Find decision-makers" })).toBeInTheDocument();
    expect(screen.queryByText(/skipped/)).not.toBeInTheDocument();
  });
});

describe("LG-017 lead list", () => {
  it("shows sizes, a dash for older leads, and links duplicates without opening the row", async () => {
    const open = vi.fn();
    const { container } = renderWithClient(
      <LeadTable
        leads={[
          { ...v5, size_label: "larger_than_ideal", stated_employees: 300 },
          { ...lead, id: ORIGINAL_ID },
          { ...v5, id: "88888888-8888-4888-8888-888888888888", possible_duplicate_of: duplicate },
        ]}
        onOpen={open}
      />,
    );

    const index = screen.getAllByRole("columnheader").findIndex((header) => header.textContent === "Size");
    const sizes = screen
      .getAllByRole("row")
      .slice(1)
      .map((row) => within(row).getAllByRole("cell")[index]?.textContent);
    expect(sizes).toEqual(["Larger than ideal: 300 employees", "—", "120 employees"]);
    const link = screen.getByRole("link", { name: "Possible duplicate of epco.co" });
    expect(link).toHaveAttribute("href", `/leads/${ORIGINAL_ID}`);
    link.addEventListener("click", (event) => event.preventDefault());
    await userEvent.click(link);
    expect(open).not.toHaveBeenCalled();
    expectNoCodes(container.textContent);
  });
});
