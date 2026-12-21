"use client";

import { useQueryClient } from "@tanstack/react-query";
import { LoaderCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { ContactStatusBadge } from "@/components/common/status-badges";
import { ErrorState, RowSkeletons, errorMessage } from "@/components/common/states";
import { Button } from "@/components/ui/button";
import { Card, CardTitle } from "@/components/ui/card";
import { ApiError } from "@/lib/api/client";
import {
  queryKeys,
  useContacts,
  useDeleteContact,
  useDeleteSiteContact,
  useRequestContacts,
} from "@/lib/api/queries";
import type { ContactList } from "@/lib/api/schemas";
import { isSearchingContacts, type LeadStatus } from "@/lib/status";
import { ContactCard } from "./contact-card";
import { WebsiteContactsBlock } from "./website-contacts";

const LOCKED = "Contacts are locked: the API has no API key configured.";
const DISABLED = "Contact discovery is disabled on the server.";
const NOT_ELIGIBLE = "This lead is not eligible for a contact search. Only qualified leads are.";

function Notice({ children }: { children: React.ReactNode }) {
  return (
    <p role="status" className="rounded-lg border border-amber-400/40 bg-amber-400/10 p-3">
      {children}
    </p>
  );
}

/** Why the search action is not offered, or null when it may be. Never actionable. */
function unavailableReason(contactsEnabled: boolean | null, eligible: boolean): string | null {
  if (contactsEnabled === false) return "Contact discovery is turned off on the server.";
  if (contactsEnabled === null) return "Contact discovery status is unavailable.";
  if (!eligible) return "Only qualified leads can be searched for decision-makers.";
  return null;
}

function requestNotice(error: ApiError): string | null {
  if (error.status === 403) return error.message === "csrf" ? "Request refused. This address is not in the console's allowed origins." : LOCKED;
  if (error.status === 409 && error.message === "contacts disabled") return DISABLED;
  if (error.status === 409 && error.message === "lead not eligible") return NOT_ELIGIBLE;
  return null;
}

interface ContactsPanelProps {
  leadId: string;
  leadStatus: LeadStatus;
  contactsEnabled: boolean | null;
  /** The domain this lead is a possible duplicate of. */
  duplicateOf?: string | null;
}

export function ContactsPanel({ leadId, leadStatus, contactsEnabled, duplicateOf = null }: ContactsPanelProps) {
  const client = useQueryClient();
  const { query, capped, restart } = useContacts(leadId);
  const request = useRequestContacts(leadId);
  const remove = useDeleteContact(leadId);
  const removeSite = useDeleteSiteContact(leadId);
  const [notice, setNotice] = useState<string | null>(null);

  // Personal data leaves the cache as soon as the panel closes.
  useEffect(
    () => () => client.removeQueries({ queryKey: queryKeys.contacts(leadId), exact: true }),
    [client, leadId],
  );

  function search() {
    setNotice(null);
    request.mutate(undefined, {
      onSuccess: () => void restart(),
      onError: (error) => {
        if (error instanceof ApiError) {
          if (error.status === 409 && error.message === "contacts search in progress") {
            void restart();
            return;
          }
          const text = requestNotice(error);
          if (text) {
            setNotice(text);
            return;
          }
        }
        toast.error("Could not request a contact search");
      },
    });
  }

  function deleteContact(contactId: string) {
    remove.mutate(contactId, {
      onSuccess: () => toast.success("Contact deleted and suppressed"),
      onError: () => toast.error("Delete failed. The contact was not removed."),
    });
  }

  function deleteSiteContact(itemId: string) {
    removeSite.mutate(itemId, {
      onSuccess: () => toast.success("Website contact deleted"),
      onError: () => toast.error("Delete failed. The website contact was not removed."),
    });
  }

  const eligible = leadStatus === "QUALIFIED" || leadStatus === "INDEXED";
  const unavailable = unavailableReason(contactsEnabled, eligible);

  const action = (label: string) =>
    unavailable ? (
      <p role="note" className="text-muted-foreground">
        {unavailable}
      </p>
    ) : (
      <Button disabled={request.isPending || notice === DISABLED} onClick={search}>
        {request.isPending ? "Requesting…" : label}
      </Button>
    );

  function body(data: ContactList) {
    if (isSearchingContacts(data.contacts_status)) {
      return capped ? (
        <div className="space-y-2">
          <p>Still searching — check back</p>
          <Button variant="outline" size="sm" onClick={() => void restart()}>
            Check again
          </Button>
        </div>
      ) : (
        <p role="status" className="flex items-center gap-2 text-muted-foreground">
          <LoaderCircle className="size-4 animate-spin" aria-hidden /> Searching for decision-makers…
        </p>
      );
    }
    switch (data.contacts_status) {
      case "NOT_REQUESTED":
        return duplicateOf === null ? (
          action("Find decision-makers")
        ) : (
          <div className="space-y-2">
            <p>
              The automatic search was skipped to save credits: this looks like the same company as {duplicateOf}.
            </p>
            {action("Find decision-makers")}
          </div>
        );
      case "NONE_FOUND":
      case "FAILED":
        return (
          <div className="space-y-2">
            <p className="text-muted-foreground">
              {data.contacts_status === "FAILED" ? "The last search failed." : "No decision-makers were found."}
            </p>
            {action("Retry search")}
          </div>
        );
      default:
        return data.items.length === 0 ? (
          <div className="space-y-2">
            <p className="text-muted-foreground">No contacts remain for this lead.</p>
            {action("Retry search")}
          </div>
        ) : (
          <ul className="space-y-2">
            {data.items.map((contact) => (
              <ContactCard key={contact.id} contact={contact} onDelete={deleteContact} />
            ))}
          </ul>
        );
    }
  }

  const forbidden = query.error instanceof ApiError && query.error.status === 403;

  return (
    <Card className="space-y-3" aria-label="Contacts">
      <div className="flex items-center justify-between">
        <CardTitle>Contacts</CardTitle>
        {query.data ? <ContactStatusBadge status={query.data.contacts_status} /> : null}
      </div>
      {notice ? <Notice>{notice}</Notice> : null}
      {forbidden ? (
        <Notice>{LOCKED}</Notice>
      ) : query.data ? (
        <>
          {body(query.data)}
          {/* Decision-makers first, then what the company publishes itself. */}
          <WebsiteContactsBlock website={query.data.website} onDelete={deleteSiteContact} />
        </>
      ) : query.isError ? (
        <ErrorState message={errorMessage(query.error)} onRetry={() => void restart()} />
      ) : (
        <RowSkeletons rows={2} />
      )}
    </Card>
  );
}
