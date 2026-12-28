import type { ContactList, LeadDetail, SourceQuote, SystemStatus, WebsiteContacts } from "@/lib/api/schemas";

export const LEAD_ID = "11111111-1111-4111-8111-111111111111";
export const CONTACT_ID = "22222222-2222-4222-8222-222222222222";
export const EMAIL = "jane.doe@acme.com";
export const PHONE = "+14155550100";
export const SCRIPT = '<script>window.__pwned = true</script>';
const NOW = "2026-12-04T10:00:00Z";

export const lead: LeadDetail = {
  id: LEAD_ID,
  run_id: null,
  domain: "acme.com",
  status: "INDEXED",
  ai_readiness_score: 9,
  qualification: {
    company_name: "Acme",
    estimated_tech_maturity: "Legacy",
    ai_readiness_score: 9,
    needs_automation: true,
    pain_points_detected: ["<img src=x onerror=alert(1)>"],
    source_quotes: [
      { text: `${SCRIPT}\nsecond line **not bold**`, url: "https://acme.com/about", is_first_party: true },
    ],
    personalized_pitch_angle: `Pitch ${SCRIPT}`,
    reasoning: "[a link](javascript:alert(1))",
  },
  created_at: NOW,
  updated_at: NOW,
  indexed_at: NOW,
  contacts_status: "FOUND",
  business_type: null,
  size_label: null,
  stated_employees: null,
  stated_locations: null,
  rejection_reasons: null,
  possible_duplicate_of: null,
  research_status: "IDLE",
  failure_kind: null,
  attempt_count: 1,
  prompt_version: "v1",
  model_name: "openai:gpt-4o-mini",
  error_logs: [],
  stated_employees_quote: null,
  stated_locations_quote: null,
  research: null,
  research_error_type: null,
};

export const EMPTY_WEBSITE: WebsiteContacts = { channels: [], people: [] };
export const SITE_EMAIL_ID = "33333333-3333-4333-8333-333333333333";
export const SITE_PERSON_ID = "44444444-4444-4444-8444-444444444444";

/** What acme.com publishes itself (LG-015). */
export const website: WebsiteContacts = {
  channels: [
    {
      id: SITE_EMAIL_ID,
      kind: "email",
      value: "sales@acme.com",
      is_role_inbox: true,
      source_url: "https://acme.com/contact",
      created_at: NOW,
    },
    {
      id: "55555555-5555-4555-8555-555555555555",
      kind: "phone",
      value: "(330) 555-1234",
      is_role_inbox: false,
      source_url: "https://acme.com/contact",
      created_at: NOW,
    },
    {
      id: "66666666-6666-4666-8666-666666666666",
      kind: "contact_page",
      value: "javascript:alert(1)",
      is_role_inbox: false,
      source_url: "https://acme.com/contact",
      created_at: NOW,
    },
  ],
  people: [
    {
      id: SITE_PERSON_ID,
      full_name: `Sam ${SCRIPT}`,
      role: "Purchasing Manager",
      quote: "Sam Lee, Purchasing Manager, handles every order.",
      email: null,
      source_url: "https://acme.com/team",
      created_at: NOW,
    },
  ],
};

export const contacts: ContactList = {
  lead_id: LEAD_ID,
  contacts_status: "FOUND",
  items: [
    {
      id: CONTACT_ID,
      full_name: "Jane Doe",
      title: "Chief Operating Officer",
      seniority: "C_LEVEL",
      persona_tier: 1,
      email: EMAIL,
      phone: PHONE,
      linkedin_url: "https://www.linkedin.com/in/jane-doe",
      verification_status: "valid",
      source_provider: "hunter",
      provider_confidence: 92,
      rank: 1,
      verified_at: NOW,
      created_at: NOW,
      updated_at: NOW,
    },
  ],
  website: EMPTY_WEBSITE,
};

export const V1_QUOTE: SourceQuote = { text: "We still take orders by phone.", url: null, is_first_party: null };
export const V2_FIRST_PARTY: SourceQuote = {
  text: "Orders are keyed in by hand.",
  url: "https://www.acme.com/about?ref=a",
  is_first_party: true,
};
export const V2_THIRD_PARTY: SourceQuote = {
  text: "Acme runs on spreadsheets.",
  url: "https://news.example.org/acme",
  is_first_party: false,
};

export function systemStatus(contactsEnabled: boolean): SystemStatus {
  return {
    api: "up",
    db: "up",
    meta_error: null,
    meta: {
      environment: "local",
      version: "0.0.0",
      llm_model: "openai:gpt-4o-mini",
      embedding_model: "text-embedding-3-small",
      collection_name: "qualified_leads",
      contacts_enabled: contactsEnabled,
      contacts_verifier: "hunter",
      contacts_retention_days: 365,
      budgets: null,
      llm_spend: null,
      balances: [],
    },
  };
}
