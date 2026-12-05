"use client";

import { Select } from "@/components/ui/input";

export function ScoreSelect({ value, onChange }: { value: number | null; onChange: (value: number | null) => void }) {
  return (
    <Select
      aria-label="Minimum score"
      value={value ?? ""}
      onChange={(event) => onChange(event.target.value ? Number(event.target.value) : null)}
    >
      <option value="">Any score</option>
      {Array.from({ length: 10 }, (_, index) => index + 1).map((score) => (
        <option key={score} value={score}>
          Score ≥ {score}
        </option>
      ))}
    </Select>
  );
}
