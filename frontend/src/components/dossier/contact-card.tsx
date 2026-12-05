"use client";

import { ExternalLink, Phone, Trash2 } from "lucide-react";
import { CopyButton } from "@/components/common/copy-button";
import { ConfirmDialog } from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tooltip } from "@/components/ui/tooltip";
import type { ContactRead } from "@/lib/api/schemas";
import { linkedInHref, telHref } from "@/lib/format";
import { VERIFICATION_TOKENS } from "@/lib/status";

export function ContactCard({ contact, onDelete }: { contact: ContactRead; onDelete: (id: string) => void }) {
  const verification = VERIFICATION_TOKENS[contact.verification_status];
  const linkedIn = linkedInHref(contact.linkedin_url);
  const tel = telHref(contact.phone);

  return (
    <li className="rounded-lg border p-3">
      <div className="flex items-start gap-3">
        <span className="font-mono text-muted-foreground">{contact.rank}</span>
        <div className="min-w-0 flex-1 space-y-1.5">
          <div>
            <p className="break-words font-medium">{contact.full_name}</p>
            <p className="break-words text-muted-foreground">{contact.title}</p>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge>{contact.seniority.replace("_", "-")}</Badge>
            <Badge className="font-mono">T{contact.persona_tier}</Badge>
            <Tooltip content={verification.help}>
              <Badge tabIndex={0} className={verification.badge}>
                {verification.label}
              </Badge>
            </Tooltip>
            <span className="font-mono text-xs text-muted-foreground">
              {contact.provider_confidence === null ? "—" : `${contact.provider_confidence}%`} confidence
            </span>
          </div>
          <div className="flex items-center gap-1">
            <span className="min-w-0 break-all font-mono text-[13px]">{contact.email}</span>
            <CopyButton value={contact.email} label="Copy email" confirmation="Email copied" />
          </div>
          {contact.phone ? (
            <div className="flex items-center gap-1">
              {tel ? (
                <a href={tel} className="inline-flex items-center gap-1.5 font-mono text-[13px] hover:underline">
                  <Phone className="size-3.5" aria-hidden />
                  {contact.phone}
                </a>
              ) : (
                <span className="font-mono text-[13px]">{contact.phone}</span>
              )}
              <CopyButton value={contact.phone} label="Copy phone" confirmation="Phone copied" />
            </div>
          ) : null}
        </div>
        <div className="flex items-center gap-1">
          {linkedIn ? (
            <Button asChild variant="ghost" size="icon">
              <a href={linkedIn} target="_blank" rel="noopener noreferrer" aria-label="Open LinkedIn profile" title="LinkedIn">
                <ExternalLink aria-hidden />
              </a>
            </Button>
          ) : null}
          <ConfirmDialog
            title="Delete and suppress this contact?"
            description="The contact is deleted and its email address is suppressed, so it will not be saved again. This cannot be undone."
            confirmLabel="Delete & suppress"
            onConfirm={() => onDelete(contact.id)}
            trigger={
              <Button variant="ghost" size="icon" aria-label="Delete & suppress">
                <Trash2 aria-hidden />
              </Button>
            }
          />
        </div>
      </div>
    </li>
  );
}
