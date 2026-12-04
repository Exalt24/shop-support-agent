import type { Metadata } from "next";
import { apiGet } from "@/lib/api";
import type { AuditEntry } from "@/lib/types";
import { PageHeader } from "@/components/ui";
import AuditView from "@/components/mui/AuditView";

export const metadata: Metadata = { title: "Audit log" };

export default async function AuditPage({ params, searchParams }: PageProps<"/[store]/audit">) {
  const { store } = await params;
  const sp = await searchParams;
  const action = (Array.isArray(sp.action) ? sp.action[0] : sp.action) ?? "";
  const page = Math.max(1, Number(Array.isArray(sp.page) ? sp.page[0] : sp.page) || 1);
  const qs = new URLSearchParams({ page: String(page), per: "30" });
  if (action) qs.set("action", action);
  const log = await apiGet<{ items: AuditEntry[]; total: number; page: number; per: number }>(`/api/t/${store}/audit?${qs}`);

  return (
    <div className="p-4 sm:p-6 lg:p-8 max-w-4xl">
      <PageHeader title="Audit log" subtitle="Everything the agent and your team did in this store. Entries can be read, never edited or deleted." />
      <AuditView store={store} action={action} items={log.items} total={log.total} page={log.page} per={log.per} />
    </div>
  );
}
