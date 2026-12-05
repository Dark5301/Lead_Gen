import { Badge } from "@/components/ui/badge";
import { cn } from "@/components/ui/cn";
import {
  CONTACT_TOKENS,
  LEAD_TOKENS,
  MATURITY_TOKENS,
  RUN_TOKENS,
  scoreToken,
  type ContactStatus,
  type LeadStatus,
  type Maturity,
  type RunStatus,
  type Token,
} from "@/lib/status";

export function Dot({ token, className }: { token: Token; className?: string }) {
  return (
    <span
      aria-hidden
      className={cn("size-2 shrink-0 rounded-full", token.dot, token.pulse && "animate-pulse", className)}
    />
  );
}

function StatusBadge({ token }: { token: Token }) {
  return (
    <Badge className={token.badge}>
      <Dot token={token} />
      {token.label}
    </Badge>
  );
}

export const LeadStatusBadge = ({ status }: { status: LeadStatus }) => (
  <StatusBadge token={LEAD_TOKENS[status]} />
);

export const RunStatusBadge = ({ status }: { status: RunStatus }) => (
  <StatusBadge token={RUN_TOKENS[status]} />
);

export const ContactStatusBadge = ({ status }: { status: ContactStatus }) => (
  <StatusBadge token={CONTACT_TOKENS[status]} />
);

export function ScoreBadge({ score }: { score: number | null }) {
  const token = scoreToken(score);
  return <Badge className={cn("min-w-7 justify-center font-mono", token.badge)}>{token.label}</Badge>;
}

export function MaturityBadge({ maturity }: { maturity: Maturity | null }) {
  if (maturity === null) return <span className="text-muted-foreground">—</span>;
  const token = MATURITY_TOKENS[maturity];
  return <Badge className={token.badge}>{token.label}</Badge>;
}
