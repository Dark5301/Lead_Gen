"use client";

import { ExternalLink, Trash2 } from "lucide-react";
import { CopyButton } from "@/components/common/copy-button";
import { ConfirmDialog } from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { SiteChannel, SitePerson, WebsiteContacts } from "@/lib/api/schemas";
import { safeSource } from "@/lib/format";

// Everything here was published on the company's own website. It is rendered
// as plain text; the only links are http(s) URLs that pass safeSource.

const CHANNEL_LABELS: Record<SiteChannel["kind"], string> = {
  email: "Email",
  phone: "Phone",
  contact_page: "Contact page",
};

function SourceLink({ url }: { url: string }) {
  const source = safeSource(url);
  if (!source) return null;
  return (
    <a
      href={source.href}
      target="_blank"
      rel="noopener noreferrer nofollow"
      className="inline-flex items-center gap-1 font-mono text-xs text-muted-foreground hover:underline"
    >
      {source.host}
      <ExternalLink className="size-3" aria-hidden />
    </a>
  );
}

function DeleteItem({ label, onConfirm }: { label: string; onConfirm: () => void }) {
  return (
    <ConfirmDialog
      title="Delete this website contact?"
      description="It is removed from this lead. An email address is also suppressed, so it will not be saved again. This cannot be undone."
      confirmLabel="Delete"
      onConfirm={onConfirm}
      trigger={
        <Button variant="ghost" size="icon" aria-label={label}>
          <Trash2 aria-hidden />
        </Button>
      }
    />
  );
}

function ChannelRow({ channel, onDelete }: { channel: SiteChannel; onDelete: (id: string) => void }) {
  const page = channel.kind === "contact_page" ? safeSource(channel.value) : null;
  return (
    <li className="flex items-start gap-3 rounded-lg border p-3">
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge>{CHANNEL_LABELS[channel.kind]}</Badge>
          {channel.is_role_inbox ? (
            <Badge className="border-amber-400/40 bg-amber-400/10">General inbox, not a decision-maker</Badge>
          ) : null}
        </div>
        {channel.kind === "contact_page" ? (
          page ? (
            <a
              href={page.href}
              target="_blank"
              rel="noopener noreferrer nofollow"
              className="inline-flex items-center gap-1 break-all font-mono text-[13px] hover:underline"
            >
              {page.href}
              <ExternalLink className="size-3" aria-hidden />
            </a>
          ) : (
            <span className="break-all font-mono text-[13px]">{channel.value}</span>
          )
        ) : (
          <div className="flex items-center gap-1">
            <span className="min-w-0 break-all font-mono text-[13px]">{channel.value}</span>
            <CopyButton
              value={channel.value}
              label={channel.kind === "email" ? "Copy website email" : "Copy website phone"}
              confirmation={channel.kind === "email" ? "Email copied" : "Phone copied"}
            />
          </div>
        )}
        {channel.kind === "contact_page" ? null : <SourceLink url={channel.source_url} />}
      </div>
      <DeleteItem label={`Delete ${CHANNEL_LABELS[channel.kind].toLowerCase()}`} onConfirm={() => onDelete(channel.id)} />
    </li>
  );
}

function PersonRow({ person, onDelete }: { person: SitePerson; onDelete: (id: string) => void }) {
  return (
    <li className="flex items-start gap-3 rounded-lg border p-3">
      <div className="min-w-0 flex-1 space-y-1">
        <p className="break-words font-medium">{person.full_name}</p>
        <p className="break-words text-muted-foreground">{person.role}</p>
        {person.email ? (
          <div className="flex items-center gap-1">
            <span className="min-w-0 break-all font-mono text-[13px]">{person.email}</span>
            <CopyButton value={person.email} label="Copy website email" confirmation="Email copied" />
          </div>
        ) : null}
        <blockquote className="whitespace-pre-wrap break-words border-l-2 border-primary/50 pl-3 text-[13px] text-muted-foreground">
          {person.quote}
        </blockquote>
        <SourceLink url={person.source_url} />
      </div>
      <DeleteItem label="Delete person" onConfirm={() => onDelete(person.id)} />
    </li>
  );
}

/** Shown only when the website published something; leads from before LG-015 have nothing. */
export function WebsiteContactsBlock({
  website,
  onDelete,
}: {
  website: WebsiteContacts;
  onDelete: (id: string) => void;
}) {
  if (website.channels.length === 0 && website.people.length === 0) return null;
  return (
    <section aria-label="From the company's website" className="space-y-2 border-t pt-3">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        From the company&apos;s website
      </h3>
      {website.channels.length > 0 ? (
        <ul className="space-y-2" aria-label="Company channels">
          {website.channels.map((channel) => (
            <ChannelRow key={channel.id} channel={channel} onDelete={onDelete} />
          ))}
        </ul>
      ) : null}
      {website.people.length > 0 ? (
        <ul className="space-y-2" aria-label="People named on the website">
          {website.people.map((person) => (
            <PersonRow key={person.id} person={person} onDelete={onDelete} />
          ))}
        </ul>
      ) : null}
    </section>
  );
}
