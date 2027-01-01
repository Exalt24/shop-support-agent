"use client";

import Link from "next/link";
import Chip from "@mui/material/Chip";
import Pagination from "@mui/material/Pagination";
import PaginationItem from "@mui/material/PaginationItem";
import Paper from "@mui/material/Paper";
import Stack from "@mui/material/Stack";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import { clock } from "@/lib/format";
import type { AuditEntry } from "@/lib/types";

export const ACTIONS: Record<string, string> = {
  "chat.reply": "Agent answered",
  "chat.escalated": "Agent handed off",
  "chat.opted_out": "Contact opted out",
  "chat.opted_in": "Contact opted back in",
  "chat.suppressed": "Nothing sent, contact opted out",
  "rules.update": "Reply rules changed",
  "handoff.claim": "Case claimed",
  "handoff.resolve": "Case resolved",
  "lookup.order": "Order looked up",
  "policy.update": "Policy edited",
};
export const FILTERS: [string, string][] = [["", "Everything"], ["chat.escalated", "Handoffs"], ["handoff.resolve", "Resolutions"], ["lookup.order", "Order lookups"], ["policy.update", "Policy edits"]];

/** One plain sentence of detail per entry, so an admin never reads raw JSON. */
export function summary(e: AuditEntry): string {
  const d = e.detail as Record<string, string | boolean | string[] | null | undefined>;
  const parts: string[] = [];
  if (d.order) parts.push(`order ${d.order}`);
  if (d.intent) parts.push(String(d.intent).replace(/_/g, " "));
  if (d.reason) parts.push(`reason: ${d.reason}`);
  if (d.found === false) parts.push("not found");
  if (Array.isArray(d.guard_violations) && d.guard_violations.length) parts.push(`${d.guard_violations.length} draft(s) blocked by the guard`);
  if (typeof d.chars === "number") parts.push(`${d.chars} characters`);
  return parts.join(" · ");
}

interface Props { store: string; action: string; items: AuditEntry[]; total: number; page: number; per: number }

/** The audit log screen in MUI: filter chips, a table with a sticky header, and a pager whose links keep the filter.
 * It is a client component because the pager builds its links with a render function, which a server page cannot pass down. */
export default function AuditView({ store, action, items, total, page, per }: Props) {
  const pages = Math.max(1, Math.ceil(total / per));
  const href = (p: number) => `/${store}/audit?${new URLSearchParams({ ...(action ? { action } : {}), page: String(p) })}`;
  return (
    <Stack spacing={2}>
      <Stack component="nav" aria-label="Filter the log" direction="row" useFlexGap sx={{ flexWrap: "wrap", gap: 1 }}>
        {FILTERS.map(([key, label]) => (
          <Chip key={key} label={label} component={Link} href={`/${store}/audit${key ? `?action=${key}` : ""}`} clickable
            color={action === key ? "primary" : "default"} variant={action === key ? "filled" : "outlined"}
            aria-current={action === key ? "page" : undefined} />
        ))}
      </Stack>
      <Paper variant="outlined">
        {items.length === 0 ? (
          <Stack sx={{ p: 4, alignItems: "center" }}>
            <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>No entries</Typography>
            <Typography color="text.secondary">Nothing matches this filter yet.</Typography>
          </Stack>
        ) : (
          <TableContainer sx={{ maxHeight: 640 }}>
            <Table stickyHeader size="small" aria-label="Audit log">
              <TableHead>
                <TableRow>
                  <TableCell>When</TableCell>
                  <TableCell>What happened</TableCell>
                  <TableCell>Detail</TableCell>
                  <TableCell>By</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {items.map((e) => (
                  <TableRow key={e.id} hover>
                    <TableCell sx={{ whiteSpace: "nowrap", color: "text.secondary" }}>{clock(e.created_at)}</TableCell>
                    <TableCell>
                      <Chip size="small" label={ACTIONS[e.action] ?? e.action} color={e.action === "chat.escalated" ? "warning" : "default"} variant="outlined" />
                    </TableCell>
                    <TableCell>{summary(e) || <Typography component="span" color="text.disabled">no detail</Typography>}</TableCell>
                    <TableCell sx={{ maxWidth: 200, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", color: "text.secondary" }}>{e.actor}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        )}
      </Paper>
      {pages > 1 && (
        <Stack direction="row" sx={{ alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 1 }}>
          <Typography variant="body2" color="text.secondary">Page {page} of {pages} · {total} entries</Typography>
          <Pagination count={pages} page={page} shape="rounded"
            renderItem={(item) => <PaginationItem component={Link} href={href(item.page ?? 1)} {...item} />} />
        </Stack>
      )}
    </Stack>
  );
}
