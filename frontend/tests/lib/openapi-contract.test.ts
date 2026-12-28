// T10: the zod mirrors and BFF allowlists match the committed OpenAPI snapshot.
import { describe, expect, it } from "vitest";
import { z } from "zod";
import * as schemas from "@/lib/api/schemas";
import { QUERY_RULES, type RuleSet } from "@/lib/server/guards";
import openapi from "../fixtures/openapi.json";

interface JsonSchema {
  $ref?: string;
  type?: string;
  enum?: string[];
  anyOf?: JsonSchema[];
  properties?: Record<string, JsonSchema>;
  minimum?: number;
  maximum?: number;
  minLength?: number;
  maxLength?: number;
}

interface Parameter {
  name: string;
  in: string;
  schema: JsonSchema;
}

const components = openapi.components.schemas as unknown as Record<string, JsonSchema>;
const paths = openapi.paths as unknown as Record<string, Record<string, { parameters?: Parameter[] }>>;

function component(name: string): JsonSchema {
  const found = components[name];
  if (!found) throw new Error(`missing component ${name}`);
  return found;
}

function resolve(schema: JsonSchema): JsonSchema {
  if (schema.$ref) return component(schema.$ref.split("/").at(-1) ?? "");
  const nonNull = schema.anyOf?.find((option) => option.type !== "null");
  return nonNull ? resolve(nonNull) : schema;
}

const objects: [string, z.ZodObject][] = [
  ["BudgetUsage", schemas.budgetUsageSchema],
  ["ContactList", schemas.contactListSchema],
  ["ContactRead", schemas.contactReadSchema],
  ["ContactRequestResponse", schemas.contactRequestResponseSchema],
  ["ErrorLogEntry", schemas.errorLogEntrySchema],
  ["LeadCounts", schemas.leadCountsSchema],
  ["LeadDetail", schemas.leadDetailSchema],
  ["LeadRead", schemas.leadReadSchema],
  ["LeadResearchRead", schemas.leadResearchSchema],
  ["ModelSpend", schemas.modelSpendSchema],
  ["MonthlyBalance", schemas.monthlyBalanceSchema],
  ["Page_LeadRead_", schemas.leadPageSchema],
  ["Page_RunListItem_", schemas.runPageSchema],
  ["PossibleDuplicate", schemas.possibleDuplicateSchema],
  ["QualificationView", schemas.companyQualificationSchema],
  ["ResearchAgainItem", schemas.researchAgainItemSchema],
  ["ResearchAgainQueue", schemas.researchAgainQueueSchema],
  ["ResearchAgainResponse", schemas.researchAgainResponseSchema],
  ["ResearchFactRead", schemas.researchFactSchema],
  ["ResearchPieceRead", schemas.researchPieceResultSchema],
  ["RunCreateResponse", schemas.runCreateResponseSchema],
  ["RunListItem", schemas.runListItemSchema],
  ["RunRead", schemas.runReadSchema],
  ["RunSummary", schemas.runSummarySchema],
  ["SectorRunParams", schemas.sectorRunParamsSchema],
  ["SectorRunRequest", schemas.sectorRunRequestSchema],
  ["SeedRunParams", schemas.seedRunParamsSchema],
  ["SeedRunRequest", schemas.seedRunRequestSchema],
  ["SiteChannelRead", schemas.siteChannelSchema],
  ["SitePersonRead", schemas.sitePersonSchema],
  ["SourceQuoteView", schemas.sourceQuoteSchema],
  ["StatedSizeQuote", schemas.statedSizeQuoteSchema],
  ["SystemMeta", schemas.systemMetaSchema],
  ["WebsiteContacts", schemas.websiteContactsSchema],
];

const enums: [string, readonly string[]][] = [
  ["LeadStatus", schemas.leadStatusSchema.options],
  ["RunStatus", schemas.runStatusSchema.options],
  ["ContactSearchStatus", schemas.contactStatusSchema.options],
  ["ContactSeniority", schemas.senioritySchema.options],
  ["ContactVerificationStatus", schemas.verificationStatusSchema.options],
  ["ContactProvider", schemas.contactProviderSchema.options],
  ["BusinessType", schemas.businessTypeSchema.options],
  ["RejectionReason", schemas.rejectionReasonSchema.options],
  ["FailureKind", schemas.failureKindSchema.options],
  ["PieceState", schemas.pieceStateSchema.options],
  ["ResearchMode", schemas.researchModeSchema.options],
  ["ResearchPiece", schemas.researchPieceSchema.options],
  ["ResearchStatus", schemas.researchStatusSchema.options],
  ["ResearchTrigger", schemas.researchTriggerSchema.options],
  ["SizeLabel", schemas.sizeLabelSchema.options],
];

describe("T10 OpenAPI contract", () => {
  it("mirrors every component the UI reads", () => {
    const covered = new Set([...objects.map(([name]) => name), ...enums.map(([name]) => name)]);
    const uncovered = Object.keys(components).filter((name) => !covered.has(name));

    expect(uncovered.sort()).toEqual(["HTTPValidationError", "ValidationError"]);
  });

  it.each(objects)("%s has the same fields and nullability", (name, schema) => {
    const properties = component(name).properties ?? {};

    expect(Object.keys(schema.shape).sort()).toEqual(Object.keys(properties).sort());
    for (const [field, definition] of Object.entries(properties)) {
      const nullable = definition.anyOf?.some((option) => option.type === "null") ?? false;
      const accepts = (schema.shape[field] as z.ZodType).safeParse(null).success;
      expect(accepts, `${name}.${field} nullability`).toBe(nullable);
      const values = resolve(definition).enum;
      if (values) {
        for (const value of values) {
          expect((schema.shape[field] as z.ZodType).safeParse(value).success, `${name}.${field}=${value}`).toBe(true);
        }
      }
    }
  });

  it.each(enums)("%s has the same members", (name, options) => {
    expect([...options].sort()).toEqual([...(component(name).enum ?? [])].sort());
  });

  it.each([
    ["/v1/runs", QUERY_RULES.runs],
    ["/v1/leads", QUERY_RULES.leads],
    ["/v1/leads/search", QUERY_RULES.search],
    ["/v1/leads/export", QUERY_RULES.export],
  ] as [string, RuleSet][])("the %s allowlist matches the API's parameters", (path, rules) => {
    const parameters = (paths[path]?.get?.parameters ?? []).filter((p) => p.in === "query");

    expect(Object.keys(rules).sort()).toEqual(parameters.map((p) => p.name).sort());
    for (const parameter of parameters) {
      const rule = rules[parameter.name];
      const schema = resolve(parameter.schema);
      if (rule?.kind === "int") expect([rule.min, rule.max]).toEqual([schema.minimum, schema.maximum]);
      if (rule?.kind === "enum") expect([...rule.values].sort()).toEqual([...(schema.enum ?? [])].sort());
      if (rule?.kind === "text") expect([rule.min, rule.max]).toEqual([schema.minLength, schema.maxLength]);
    }
  });
});
