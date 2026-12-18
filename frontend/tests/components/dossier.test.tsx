// T9: untrusted text stays text; contacts are lazy, short-lived and never echoed.
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ContactsPanel } from "@/components/dossier/contacts-panel";
import { DossierDrawer } from "@/components/dossier/dossier-drawer";
import { ErrorLogs } from "@/components/dossier/error-logs";
import { LeadDossier } from "@/components/dossier/lead-dossier";
import { SourceQuotes } from "@/components/dossier/qualification-sections";
import type { ContactList, LeadDetail, SourceQuote } from "@/lib/api/schemas";
import {
  CONTACT_ID,
  EMAIL,
  LEAD_ID,
  PHONE,
  SCRIPT,
  V1_QUOTE,
  V2_FIRST_PARTY,
  V2_THIRD_PARTY,
  EMPTY_WEBSITE,
  SITE_EMAIL_ID,
  SITE_PERSON_ID,
  contacts,
  lead,
  systemStatus,
  website,
} from "./fixtures";
import { json, mockBff, renderWithClient, type Call } from "./harness";

vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), warning: vi.fn() }),
}));

const isContacts = (call: Call) => call.url.endsWith("/contacts");
const contactsKey = ["contacts", LEAD_ID];

const enabled = { leadStatus: "INDEXED", contactsEnabled: true } as const;

const standard = (call: Call) =>
  isContacts(call)
    ? json(contacts)
    : call.url.endsWith("/detail")
      ? json(lead)
      : call.url.endsWith("/system")
        ? json(systemStatus(true))
        : json({}, 404);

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
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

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

  it("hides the pitch of a lead that did not pass and keeps the reasoning", async () => {
    const failed: LeadDetail = {
      ...lead,
      status: "DISQUALIFIED",
      contacts_status: "NOT_REQUESTED",
      qualification: { ...lead.qualification!, personalized_pitch_angle: null, reasoning: "Too small to need it." },
    };
    mockBff((call) => (call.url.endsWith("/detail") ? json(failed) : standard(call)));
    renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    await userEvent.click(await screen.findByRole("button", { name: "Reasoning" }));

    expect(screen.getByText("Too small to need it.")).toBeInTheDocument();
    expect(screen.queryByText("Pitch angle")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy pitch" })).not.toBeInTheDocument();
  });

  it("shows only links that pass validation", async () => {
    const bad: ContactList = {
      ...contacts,
      items: contacts.items.map((item) => ({ ...item, linkedin_url: "javascript:alert(1)", phone: "call me" })),
    };
    mockBff(() => json(bad));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

    await screen.findByText(EMAIL);

    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});

describe("T9 delete and suppress", () => {
  it("focuses Cancel and sends nothing when cancelled", async () => {
    const calls = mockBff(standard);
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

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
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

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
    website: EMPTY_WEBSITE,
  });

  it.each([
    ["NOT_REQUESTED", "Find decision-makers"],
    ["NONE_FOUND", "Retry search"],
    ["FAILED", "Retry search"],
  ] as const)("offers the right action for %s", async (status, label) => {
    mockBff(() => json(state(status)));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

    expect(await screen.findByRole("button", { name: label })).toBeEnabled();
  });

  it("explains a 403", async () => {
    mockBff(() => json({ detail: "contacts require api key" }, 403));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

    expect(await screen.findByText(/Contacts are locked/)).toBeInTheDocument();
  });

  it("disables the action after a 409 disabled", async () => {
    mockBff((call) =>
      call.method === "POST" ? json({ detail: "contacts disabled" }, 409) : json(state("NOT_REQUESTED")),
    );
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

    await userEvent.click(await screen.findByRole("button", { name: "Find decision-makers" }));

    expect(await screen.findByText(/disabled on the server/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Find decision-makers" })).toBeDisabled();
  });

  it("stops polling after 36 polls", async () => {
    vi.useFakeTimers();
    const calls = mockBff(() => json(state("SEARCHING")));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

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

// T12-T16: source quotes and contact gating (LG-013, R25).
const withQuotes = (source_quotes: SourceQuote[]): LeadDetail => ({
  ...lead,
  qualification: { ...lead.qualification!, source_quotes },
});

const leadWith = (quotes: SourceQuote[]) => (call: Call) =>
  call.url.endsWith("/detail") ? json(withQuotes(quotes)) : standard(call);

describe("T12 v2 source quotes", () => {
  it("renders a safe link and a first- or third-party badge", async () => {
    mockBff(leadWith([V2_FIRST_PARTY, V2_THIRD_PARTY]));
    renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    const first = await screen.findByRole("link", { name: /www\.acme\.com/ });
    expect(first).toHaveAttribute("href", "https://www.acme.com/about?ref=a");
    expect(first).toHaveAttribute("target", "_blank");
    expect(first).toHaveAttribute("rel", "noopener noreferrer nofollow");
    const second = screen.getByRole("link", { name: /news\.example\.org/ });
    expect(second).toHaveAttribute("rel", "noopener noreferrer nofollow");
    expect(screen.getByText("First-party")).toBeInTheDocument();
    expect(screen.getByText("Third-party")).toBeInTheDocument();
    expect(screen.queryByText("Source not recorded")).not.toBeInTheDocument();
  });
});

describe("T13 v1 source quotes", () => {
  it("shows the text, says the source is not recorded and adds no badge", async () => {
    mockBff(leadWith([V1_QUOTE]));
    const { container } = renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    expect(await screen.findByText(V1_QUOTE.text)).toBeInTheDocument();
    expect(screen.getByText("Source not recorded")).toBeInTheDocument();
    expect(screen.queryByText("First-party")).not.toBeInTheDocument();
    expect(screen.queryByText("Third-party")).not.toBeInTheDocument();
    expect(container.querySelector("ol a")).toBeNull();
  });
});

describe("T14 contacts need a qualified lead", () => {
  const notRequested: ContactList = { lead_id: LEAD_ID, contacts_status: "NOT_REQUESTED", items: [], website: EMPTY_WEBSITE };

  it.each(["DISQUALIFIED", "FAILED", "DISCOVERED", "ENRICHING"] as const)(
    "offers no search for a %s lead",
    async (leadStatus) => {
      mockBff(() => json(notRequested));
      renderWithClient(<ContactsPanel leadId={LEAD_ID} leadStatus={leadStatus} contactsEnabled />);

      expect(await screen.findByRole("note")).toHaveTextContent(
        "Only qualified leads can be searched for decision-makers.",
      );
      expect(screen.queryByRole("button", { name: "Find decision-makers" })).not.toBeInTheDocument();
    },
  );

  it.each(["QUALIFIED", "INDEXED"] as const)("offers the search for a %s lead", async (leadStatus) => {
    mockBff(() => json(notRequested));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} leadStatus={leadStatus} contactsEnabled />);

    expect(await screen.findByRole("button", { name: "Find decision-makers" })).toBeEnabled();
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });

  it("still lists and deletes the contacts of a lead that is no longer eligible", async () => {
    mockBff(() => json(contacts));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} leadStatus="FAILED" contactsEnabled />);

    expect(await screen.findByText(EMAIL)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Delete & suppress" })).toBeEnabled();
  });
});

describe("T15 contacts need the feature on", () => {
  const notRequested: ContactList = { lead_id: LEAD_ID, contacts_status: "NOT_REQUESTED", items: [], website: EMPTY_WEBSITE };

  it.each([
    [false, "Contact discovery is turned off on the server."],
    [null, "Contact discovery status is unavailable."],
  ] as const)("offers no search when contactsEnabled is %s", async (contactsEnabled, text) => {
    mockBff(() => json(notRequested));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} leadStatus="QUALIFIED" contactsEnabled={contactsEnabled} />);

    expect(await screen.findByRole("note")).toHaveTextContent(text);
    expect(screen.queryByRole("button", { name: "Find decision-makers" })).not.toBeInTheDocument();
  });

  it("takes the dossier's setting from the system status", async () => {
    mockBff((call) => (call.url.endsWith("/system") ? json(systemStatus(false)) : standard(call)));
    renderWithClient(<LeadDossier leadId={LEAD_ID} />);

    await screen.findByText(EMAIL);

    expect(screen.queryByRole("button", { name: /Find decision-makers|Retry search/ })).not.toBeInTheDocument();
  });

  it("treats an unreadable system status as unknown, not as enabled", async () => {
    mockBff((call) => (call.url.endsWith("/system") ? json({}, 502) : json({ ...contacts, items: [], contacts_status: "NOT_REQUESTED" })));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} leadStatus="QUALIFIED" contactsEnabled={null} />);

    expect(await screen.findByRole("note")).toHaveTextContent("unavailable");
  });
});

describe("T16 unsafe source URLs", () => {
  it.each([
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "//evil.example/x",
    "not a url",
    "",
  ])("never renders %j as a link", (url) => {
    const { container } = renderWithClient(
      <SourceQuotes quotes={[{ text: "quote", url, is_first_party: true }]} />,
    );

    expect(container.querySelector("a")).toBeNull();
    expect(container.querySelector('[href^="javascript:"]')).toBeNull();
    expect(screen.getByText("Source not recorded")).toBeInTheDocument();
  });
});

describe("error log labels", () => {
  const entry = (error_type: string): LeadDetail["error_logs"][number] => ({
    at: "2026-12-04T10:00:00Z",
    stage: "enrichment",
    error_type,
    message: "msg",
    retryable: false,
    attempt: 1,
  });

  it("shows a plain label for identity failures and the raw type for others", async () => {
    renderWithClient(<ErrorLogs entries={[entry("DomainRedirected"), entry("UpstreamError")]} />);

    await userEvent.click(screen.getByRole("button", { name: /Error log/ }));

    expect(screen.getByText("Redirects to another domain")).toBeInTheDocument();
    expect(screen.queryByText("DomainRedirected")).not.toBeInTheDocument();
    expect(screen.getByText("UpstreamError")).toBeInTheDocument();
  });
});

describe("LG-015 website contacts", () => {
  const withWebsite: ContactList = { ...contacts, website };

  it("lists what the website publishes after the decision-makers", async () => {
    mockBff(() => json(withWebsite));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

    const block = await screen.findByRole("region", { name: "From the company's website" });
    const panelText = screen.getByLabelText("Contacts").textContent ?? "";

    expect(panelText.indexOf(EMAIL)).toBeLessThan(panelText.indexOf("From the company"));
    expect(within(block).getByText("sales@acme.com")).toBeInTheDocument();
    expect(within(block).getByText("General inbox, not a decision-maker")).toBeInTheDocument();
    expect(within(block).getByText("(330) 555-1234")).toBeInTheDocument();
    // A person's name is text, never markup; the role and the source are shown.
    expect(within(block).getByText(`Sam ${SCRIPT}`)).toBeInTheDocument();
    expect(within(block).getByText("Purchasing Manager")).toBeInTheDocument();
    const people = within(block).getByRole("list", { name: "People named on the website" });
    expect(within(people).getByRole("link", { name: /acme\.com/ })).toHaveAttribute("href", "https://acme.com/team");
    // An unsafe contact page is shown as text, not as a link.
    expect(within(block).getByText("javascript:alert(1)").closest("a")).toBeNull();
    expect(document.querySelector("script")).toBeNull();
  });

  it("shows nothing for a lead without website contacts", async () => {
    mockBff(() => json(contacts));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

    await screen.findByText(EMAIL);

    expect(screen.queryByText("From the company's website")).not.toBeInTheDocument();
  });

  it("still shows the website block when contact discovery is off", async () => {
    mockBff(() => json({ ...withWebsite, items: [], contacts_status: "NOT_REQUESTED" }));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} leadStatus="INDEXED" contactsEnabled={false} />);

    expect(await screen.findByText("sales@acme.com")).toBeInTheDocument();
  });

  it("deletes a website item through its own route", async () => {
    const calls = mockBff((call) => (call.method === "DELETE" ? new Response(null, { status: 204 }) : json(withWebsite)));
    renderWithClient(<ContactsPanel leadId={LEAD_ID} {...enabled} />);

    await userEvent.click(await screen.findByRole("button", { name: "Delete person" }));
    await userEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Delete" }));

    await waitFor(() =>
      expect(calls.filter((call) => call.method === "DELETE").map((call) => call.url)).toEqual([
        `/api/bff/leads/${LEAD_ID}/contacts/site/${SITE_PERSON_ID}`,
      ]),
    );
    expect(toast.success).toHaveBeenCalledWith("Website contact deleted");
    expect(toastText()).not.toContain("Sam");
    expect(SITE_EMAIL_ID).not.toBe(SITE_PERSON_ID);
  });
});
