// T9: untrusted text stays text; contacts are lazy, short-lived and never echoed.
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ContactsPanel } from "@/components/dossier/contacts-panel";
import { DossierDrawer } from "@/components/dossier/dossier-drawer";
import { LeadDossier } from "@/components/dossier/lead-dossier";
import type { ContactList } from "@/lib/api/schemas";
import { CONTACT_ID, EMAIL, LEAD_ID, PHONE, SCRIPT, contacts, lead } from "./fixtures";
import { json, mockBff, renderWithClient, type Call } from "./harness";

vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), warning: vi.fn() }),
}));

const isContacts = (call: Call) => call.url.endsWith("/contacts");
const contactsKey = ["contacts", LEAD_ID];

const standard = (call: Call) =>
  isContacts(call) ? json(contacts) : call.url.endsWith("/detail") ? json(lead) : json({}, 404);

const toastText = () =>
  JSON.stringify([
    ...vi.mocked(toast.success).mock.calls,
    ...vi.mocked(toast.error).mock.calls,
    ...vi.mocked(toast).mock.calls,
  ]);

beforeEach(() => vi.clearAllMocks());
afterEach(() => vi.useRealTimers());

describe("T9 untrusted text", () => {
  it("renders model and web text literally", async () => {
    mockBff(standard);
    const { container } = renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    expect(await screen.findByText(`Pitch ${SCRIPT}`)).toBeInTheDocument();
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    const quote = container.querySelector("blockquote");
    expect(quote?.textContent).toBe(`${SCRIPT}\nsecond line **not bold**`);
    expect(quote).toHaveClass("whitespace-pre-wrap");
    expect(screen.queryByText(/a link/)).not.toBeInTheDocument(); // reasoning starts collapsed
    await userEvent.click(screen.getByRole("button", { name: "Reasoning" }));
    expect(screen.getByText("[a link](javascript:alert(1))")).toBeInTheDocument();
    expect(document.querySelector("script, img")).toBeNull();
    expect(document.querySelector('a[href^="javascript:"]')).toBeNull();
    expect(document.title).not.toContain("Acme");
  });
});

describe("T9 contacts lifecycle", () => {
  it("fetches nothing while the drawer is closed and clears the cache on close", async () => {
    const calls = mockBff(standard);
    const view = renderWithClient(<DossierDrawer leadId={null} onClose={() => {}} />);
    expect(calls).toHaveLength(0);

    view.rerender(<DossierDrawer leadId={LEAD_ID} onClose={() => {}} />);
    expect(await screen.findByText(EMAIL)).toBeInTheDocument();
    expect(calls.filter(isContacts)).toHaveLength(1);

    view.rerender(<DossierDrawer leadId={null} onClose={() => {}} />);
    await waitFor(() => expect(view.client.getQueryCache().find({ queryKey: contactsKey })).toBeUndefined());
    expect(JSON.stringify(view.client.getQueryCache().getAll().map((q) => q.state.data))).not.toContain(EMAIL);
    expect(window.localStorage.length).toBe(0);
  });

  it("copies email and phone without repeating them in a toast or log", async () => {
    mockBff(standard);
    const logs = (["log", "info", "warn", "error"] as const).map((level) => vi.spyOn(console, level));
    const user = userEvent.setup();
    const write = vi.spyOn(navigator.clipboard, "writeText");
    renderWithClient(<ContactsPanel leadId={LEAD_ID} />);

    await user.click(await screen.findByRole("button", { name: "Copy email" }));
    await user.click(screen.getByRole("button", { name: "Copy phone" }));

    expect(write.mock.calls).toEqual([[EMAIL], [PHONE]]);
    expect(vi.mocked(toast.success).mock.calls).toEqual([["Email copied"], ["Phone copied"]]);
    expect(toastText()).not.toContain(EMAIL);
    expect(toastText()).not.toContain(PHONE);
    expect(JSON.stringify(logs.map((spy) => spy.mock.calls))).not.toContain(EMAIL);
  });

  it("copies the pitch with a fixed message", async () => {
    mockBff(standard);
    const user = userEvent.setup();
    renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    await user.click(await screen.findByRole("button", { name: "Copy pitch" }));

    expect(toast.success).toHaveBeenCalledWith("Pitch copied");
  });

  it("shows only links that pass validation", async () => {
    const bad: ContactList = {
      ...contacts,
      items: contacts.items.map((item) => ({ ...item, linkedin_url: "javascript:alert(1)", phone: "call me" })),
    };
    mockBff(() => json(bad));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} />);

    await screen.findByText(EMAIL);

    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});

describe("T9 delete and suppress", () => {
  it("focuses Cancel and sends nothing when cancelled", async () => {
    const calls = mockBff(standard);
    renderWithClient(<ContactsPanel leadId={LEAD_ID} />);

    await userEvent.click(await screen.findByRole("button", { name: "Delete & suppress" }));
    const dialog = screen.getByRole("alertdialog");

    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(calls.filter((call) => call.method === "DELETE")).toHaveLength(0);
  });

  it("removes the row at once and restores it if the delete fails", async () => {
    let release: (response: Response) => void = () => {};
    let reads = 0;
    const calls = mockBff((call) => {
      if (call.method === "DELETE") return new Promise<Response>((resolve) => (release = resolve));
      reads += 1;
      return reads === 1 ? json(contacts) : new Promise<Response>(() => {});
    });
    renderWithClient(<ContactsPanel leadId={LEAD_ID} />);

    await userEvent.click(await screen.findByRole("button", { name: "Delete & suppress" }));
    await userEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Delete & suppress" }));

    await waitFor(() => expect(screen.queryByText(EMAIL)).not.toBeInTheDocument());
    const sent = calls.find((call) => call.method === "DELETE");
    expect(sent?.url).toBe(`/api/bff/leads/${LEAD_ID}/contacts/${CONTACT_ID}`);
    expect(sent?.headers["X-LeadGen-CSRF"]).toBe("1");

    await act(async () => release(json({ detail: "api error" }, 500)));

    expect(await screen.findByText(EMAIL)).toBeInTheDocument();
    expect(toastText()).not.toContain(EMAIL);
  });
});

describe("T9 contact states", () => {
  const state = (contacts_status: ContactList["contacts_status"]): ContactList => ({
    lead_id: LEAD_ID,
    contacts_status,
    items: [],
  });

  it.each([
    ["NOT_REQUESTED", "Find decision-makers"],
    ["NONE_FOUND", "Retry search"],
    ["FAILED", "Retry search"],
  ] as const)("offers the right action for %s", async (status, label) => {
    mockBff(() => json(state(status)));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} />);

    expect(await screen.findByRole("button", { name: label })).toBeEnabled();
  });

  it("explains a 403", async () => {
    mockBff(() => json({ detail: "contacts require api key" }, 403));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} />);

    expect(await screen.findByText(/Contacts are locked/)).toBeInTheDocument();
  });

  it("disables the action after a 409 disabled", async () => {
    mockBff((call) =>
      call.method === "POST" ? json({ detail: "contacts disabled" }, 409) : json(state("NOT_REQUESTED")),
    );
    renderWithClient(<ContactsPanel leadId={LEAD_ID} />);

    await userEvent.click(await screen.findByRole("button", { name: "Find decision-makers" }));

    expect(await screen.findByText(/disabled on the server/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Find decision-makers" })).toBeDisabled();
  });

  it("stops polling after 36 polls", async () => {
    vi.useFakeTimers();
    const calls = mockBff(() => json(state("SEARCHING")));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} />);

    for (let step = 0; step < 45; step += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5_000);
      });
    }

    expect(calls).toHaveLength(37);
    expect(screen.getByText("Still searching — check back")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(calls).toHaveLength(38);
  });
});
