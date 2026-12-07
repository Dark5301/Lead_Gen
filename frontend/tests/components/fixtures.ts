import type { ContactList, LeadDetail, SourceQuote, SystemStatus } from "@/lib/api/schemas";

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
  attempt_count: 1,
  prompt_version: "v1",
  model_name: "openai:gpt-4o-mini",
  error_logs: [],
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
    },
  };
}
