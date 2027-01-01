"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { api } from "@/lib/client";
import type { RuleSet } from "@/lib/types";

const CHOICES: { value: RuleSet; title: string; body: string }[] = [
  { value: "shop", title: "Shop", body: "Orders, products and the policy. Figures must be in the facts, and no refund or discount promises." },
  { value: "insurance", title: "Insurance lead desk", body: "Approved answers only. Approval, cover, premiums and payouts go to a licensed person." },
];

/** Saved at once and recorded in the audit log. The next message is answered under the new rules. */
export default function RulesPicker({ store, initial }: { store: string; initial: RuleSet }) {
  const router = useRouter();
  const [value, setValue] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function pick(next: RuleSet) {
    setBusy(true);
    setError(null);
    try {
      await api(`/api/t/${store}/settings/rules`, "PUT", { rules: next });
      setValue(next);
      router.refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Something went wrong.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <fieldset disabled={busy} className="space-y-2">
      <legend className="sr-only">Reply rules</legend>
      {CHOICES.map((c) => (
        <label key={c.value} className="flex items-start gap-3 rounded-lg border border-line px-3.5 py-3 cursor-pointer has-[:checked]:border-accent">
          <input type="radio" name="rules" value={c.value} checked={value === c.value} onChange={() => pick(c.value)} className="mt-1" />
          <span>
            <span className="block text-sm font-medium">{c.title}</span>
            <span className="block text-sm text-ink-2">{c.body}</span>
          </span>
        </label>
      ))}
      {error && <p role="alert" className="text-sm text-bad">{error}</p>}
    </fieldset>
  );
}