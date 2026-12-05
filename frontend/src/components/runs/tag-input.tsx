"use client";

import { X } from "lucide-react";
import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";

const MAX_TAGS = 10;

export function TagInput({
  id,
  value,
  onChange,
}: {
  id: string;
  value: readonly string[];
  onChange: (tags: string[]) => void;
}) {
  const [draft, setDraft] = useState("");

  function commit() {
    const tag = draft.trim();
    if (tag.length < 2 || tag.length > 50 || value.length >= MAX_TAGS) return;
    if (!value.some((existing) => existing.toLowerCase() === tag.toLowerCase())) {
      onChange([...value, tag]);
    }
    setDraft("");
  }

  return (
    <div className="space-y-1.5">
      <Input
        id={id}
        value={draft}
        maxLength={50}
        disabled={value.length >= MAX_TAGS}
        placeholder="Type a keyword and press Enter"
        onChange={(event) => setDraft(event.target.value)}
        onBlur={commit}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === ",") {
            event.preventDefault();
            commit();
          }
        }}
      />
      <p className="text-xs text-muted-foreground">
        {value.length} / {MAX_TAGS} keywords, 2–50 characters each
      </p>
      {value.length > 0 ? (
        <ul className="flex flex-wrap gap-1.5">
          {value.map((tag) => (
            <li key={tag}>
              <Badge>
                {tag}
                <button
                  type="button"
                  aria-label={`Remove keyword ${tag}`}
                  onClick={() => onChange(value.filter((other) => other !== tag))}
                >
                  <X className="size-3" aria-hidden />
                </button>
              </Badge>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
