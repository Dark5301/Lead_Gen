import { Card, CardTitle } from "@/components/ui/card";
import type { LeadDetail } from "@/lib/api/schemas";
import { reasonText, sizeText } from "@/lib/company";
import { safeSource } from "@/lib/format";
import { BUSINESS_TYPE_LABELS } from "@/lib/status";

function SizeQuote({ quote }: { quote: LeadDetail["stated_employees_quote"] }) {
  if (quote === null) return null;
  const source = safeSource(quote.url);
  return (
    <p className="break-words text-xs text-muted-foreground">
      “{quote.text}”
      {source ? (
        <>
          {" "}
          <a href={source.href} target="_blank" rel="noopener noreferrer nofollow" className="font-mono hover:underline">
            {source.host}
          </a>
        </>
      ) : null}
    </p>
  );
}

/** What kind of company it is and how big; nothing for a lead judged before v5. */
export function CompanySection({ lead }: { lead: LeadDetail }) {
  const size = sizeText(lead);
  if (lead.business_type === null || size === null) return null;
  return (
    <Card aria-label="Company">
      <CardTitle>Company</CardTitle>
      <dl className="mt-2 space-y-2">
        <div>
          <dt className="text-xs text-muted-foreground">Business type</dt>
          <dd>{BUSINESS_TYPE_LABELS[lead.business_type]}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">Size</dt>
          <dd>
            {size}
            <SizeQuote quote={lead.stated_employees_quote} />
            <SizeQuote quote={lead.stated_locations_quote} />
          </dd>
        </div>
      </dl>
    </Card>
  );
}

export function RejectionReasons({ lead }: { lead: LeadDetail }) {
  if (!lead.rejection_reasons?.length) return null;
  return (
    <Card aria-label="Why it was rejected">
      <CardTitle>Why it was rejected</CardTitle>
      <ul className="mt-2 list-disc space-y-1 pl-5">
        {lead.rejection_reasons.map((reason) => (
          <li key={reason}>{reasonText(reason, lead)}</li>
        ))}
      </ul>
    </Card>
  );
}
