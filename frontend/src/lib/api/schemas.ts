/**
 * Zod mirrors of the API's DTOs. tests/lib/openapi-contract.test.ts compares
 * them with the committed OpenAPI snapshot, so drift fails the build.
 */
import { z } from "zod";
import {
  BUSINESS_TYPES,
  CONTACT_STATUSES,
  LEAD_STATUSES,
  MATURITIES,
  REJECTION_REASONS,
  RUN_STATUSES,
  SENIORITIES,
  SIZE_LABELS,
  VERIFICATION_STATUSES,
} from "@/lib/status";

const id = z.guid();
const timestamp = z.iso.datetime({ offset: true });
const count = z.number().int().min(0);
const score = z.number().int().min(1).max(10);
const companySize = z.enum(["smb", "mid_market", "enterprise"]);

export const leadStatusSchema = z.enum(LEAD_STATUSES);
export const runStatusSchema = z.enum(RUN_STATUSES);
export const contactStatusSchema = z.enum(CONTACT_STATUSES);
export const verificationStatusSchema = z.enum(VERIFICATION_STATUSES);
export const senioritySchema = z.enum(SENIORITIES);
export const businessTypeSchema = z.enum(BUSINESS_TYPES);
export const sizeLabelSchema = z.enum(SIZE_LABELS);
export const rejectionReasonSchema = z.enum(REJECTION_REASONS);
export const contactProviderSchema = z.enum(["hunter"]);

export const sourceQuoteSchema = z.object({
  text: z.string(),
  url: z.string().url().nullable(),
  is_first_party: z.boolean().nullable(),
});

export const companyQualificationSchema = z.object({
  company_name: z.string(),
  estimated_tech_maturity: z.enum(MATURITIES),
  ai_readiness_score: score,
  needs_automation: z.boolean(),
  pain_points_detected: z.array(z.string()),
  source_quotes: z.array(sourceQuoteSchema),
  // null unless the lead passed (QUALIFIED or INDEXED).
  personalized_pitch_angle: z.string().nullable(),
  reasoning: z.string(),
});

export const errorLogEntrySchema = z.object({
  at: timestamp,
  stage: z.enum(["discovery", "enrichment", "qualification", "indexing", "contacts"]),
  error_type: z.string(),
  message: z.string(),
  retryable: z.boolean(),
  attempt: count,
});

// New runs. The API also refuses more than RUN_DOMAIN_LIMIT domains once
// duplicates are removed; the form checks that before sending.
export const seedRunRequestSchema = z.object({
  mode: z.literal("seed"),
  seed_domains: z.array(z.string().min(1).max(2048)).min(1).max(500),
});

export const sectorRunRequestSchema = z.object({
  mode: z.literal("sector"),
  sector: z.string().min(2).max(100),
  region: z.string().min(2).max(100),
  keywords: z.array(z.string().min(2).max(50)).max(10),
  company_size: companySize.nullable(),
});

export const runInputSchema = z.discriminatedUnion("mode", [
  seedRunRequestSchema,
  sectorRunRequestSchema,
]);

// Stored runs as the API returns them: the same fields (a run created before
// LG-015 can hold up to 500 seeds; the API drops its old max_domains).
export const seedRunParamsSchema = seedRunRequestSchema;
export const sectorRunParamsSchema = sectorRunRequestSchema;

export const runSummarySchema = z.object({
  id,
  status: runStatusSchema,
  input_params: runInputSchema,
  error: errorLogEntrySchema.nullable(),
  created_at: timestamp,
  updated_at: timestamp,
  started_at: timestamp.nullable(),
  finished_at: timestamp.nullable(),
});

export const leadCountsSchema = z.object({
  discovered: count,
  enriching: count,
  qualified: count,
  disqualified: count,
  indexed: count,
  failed: count,
});

export const runReadSchema = z.object({ run: runSummarySchema, lead_counts: leadCountsSchema });

export const runListItemSchema = z.object({
  id,
  status: runStatusSchema,
  mode: z.enum(["seed", "sector"]),
  label: z.string(),
  seed_count: count.nullable(),
  company_size: companySize.nullable(),
  error_type: z.string().nullable(),
  created_at: timestamp,
  updated_at: timestamp,
  started_at: timestamp.nullable(),
  finished_at: timestamp.nullable(),
  lead_counts: leadCountsSchema,
});

export const runCreateResponseSchema = z.object({
  run_id: id,
  status: runStatusSchema,
  accepted_count: count,
  rejected_inputs: z.array(z.string()),
});

export const possibleDuplicateSchema = z.object({ id, domain: z.string() });

export const statedSizeQuoteSchema = z.object({ text: z.string(), url: z.string() });

export const leadReadSchema = z.object({
  id,
  run_id: id.nullable(),
  domain: z.string(),
  status: leadStatusSchema,
  ai_readiness_score: score.nullable(),
  qualification: companyQualificationSchema.nullable(),
  created_at: timestamp,
  updated_at: timestamp,
  indexed_at: timestamp.nullable(),
  contacts_status: contactStatusSchema,
  // null for a lead judged by prompt v1 to v4 (LG-017).
  business_type: businessTypeSchema.nullable(),
  size_label: sizeLabelSchema.nullable(),
  stated_employees: z.number().int().nullable(),
  stated_locations: z.number().int().nullable(),
  rejection_reasons: z.array(rejectionReasonSchema).nullable(),
  possible_duplicate_of: possibleDuplicateSchema.nullable(),
});

export const leadDetailSchema = leadReadSchema.extend({
  attempt_count: count,
  prompt_version: z.string().nullable(),
  model_name: z.string().nullable(),
  error_logs: z.array(errorLogEntrySchema),
  stated_employees_quote: statedSizeQuoteSchema.nullable(),
  stated_locations_quote: statedSizeQuoteSchema.nullable(),
});

export const contactReadSchema = z.object({
  id,
  full_name: z.string(),
  title: z.string(),
  seniority: senioritySchema,
  persona_tier: z.number().int().min(1).max(3),
  email: z.string(),
  phone: z.string().nullable(),
  linkedin_url: z.string().nullable(),
  verification_status: verificationStatusSchema,
  source_provider: contactProviderSchema,
  provider_confidence: z.number().int().min(0).max(100).nullable(),
  rank: z.number().int().min(1).max(5),
  verified_at: timestamp.nullable(),
  created_at: timestamp,
  updated_at: timestamp,
});

// What the lead's own website publishes (LG-015). Personal data, like contacts.
export const siteChannelSchema = z.object({
  id,
  kind: z.enum(["email", "phone", "contact_page"]),
  value: z.string(),
  is_role_inbox: z.boolean(),
  source_url: z.string(),
  created_at: timestamp,
});

export const sitePersonSchema = z.object({
  id,
  full_name: z.string(),
  role: z.string(),
  quote: z.string(),
  email: z.string().nullable(),
  source_url: z.string(),
  created_at: timestamp,
});

export const websiteContactsSchema = z.object({
  channels: z.array(siteChannelSchema).max(11),
  people: z.array(sitePersonSchema).max(10),
});

export const contactListSchema = z.object({
  lead_id: id,
  contacts_status: contactStatusSchema,
  items: z.array(contactReadSchema),
  website: websiteContactsSchema,
});

export const contactRequestResponseSchema = z.object({
  lead_id: id,
  contacts_status: contactStatusSchema,
});

export const budgetUsageSchema = z.object({
  meter: z.enum(["hunter_search", "hunter_verify", "tavily", "llm"]),
  used: count,
  cap: count.nullable(),
  halted: z.boolean(),
  resets_at: timestamp,
});

export const systemMetaSchema = z.object({
  environment: z.enum(["local", "staging", "production"]),
  version: z.string(),
  llm_model: z.string(),
  embedding_model: z.string(),
  collection_name: z.string(),
  contacts_enabled: z.boolean(),
  contacts_verifier: z.enum(["hunter", "none"]),
  contacts_retention_days: count.nullable(),
  budgets: z.array(budgetUsageSchema).nullable(),
});

/** Produced by the BFF itself, so it has no OpenAPI counterpart. */
export const systemStatusSchema = z.object({
  api: z.enum(["up", "down"]),
  db: z.enum(["up", "down", "unknown"]),
  meta: systemMetaSchema.nullable(),
  meta_error: z.string().nullable(),
});

export const pageSchema = <T extends z.ZodType>(item: T) =>
  z.object({ items: z.array(item), next_cursor: z.string().nullable() });

export const runPageSchema = pageSchema(runListItemSchema);
export const leadPageSchema = pageSchema(leadReadSchema);

export type SourceQuote = z.infer<typeof sourceQuoteSchema>;
export type CompanyQualification = z.infer<typeof companyQualificationSchema>;
export type ErrorLogEntry = z.infer<typeof errorLogEntrySchema>;
export type RunInput = z.infer<typeof runInputSchema>;
export type LeadCounts = z.infer<typeof leadCountsSchema>;
export type RunRead = z.infer<typeof runReadSchema>;
export type RunListItem = z.infer<typeof runListItemSchema>;
export type RunPage = z.infer<typeof runPageSchema>;
export type RunCreateResponse = z.infer<typeof runCreateResponseSchema>;
export type LeadRead = z.infer<typeof leadReadSchema>;
export type LeadDetail = z.infer<typeof leadDetailSchema>;
export type LeadPage = z.infer<typeof leadPageSchema>;
export type ContactRead = z.infer<typeof contactReadSchema>;
export type ContactList = z.infer<typeof contactListSchema>;
export type SiteChannel = z.infer<typeof siteChannelSchema>;
export type SitePerson = z.infer<typeof sitePersonSchema>;
export type WebsiteContacts = z.infer<typeof websiteContactsSchema>;
export type BudgetUsage = z.infer<typeof budgetUsageSchema>;
export type SystemMeta = z.infer<typeof systemMetaSchema>;
export type SystemStatus = z.infer<typeof systemStatusSchema>;
