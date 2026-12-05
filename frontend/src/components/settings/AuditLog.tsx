"use client";

import { ErrorBox, Spinner } from "@/components/ui";
import { fmtDateTime } from "@/lib/format";
import { useLoad } from "@/lib/useLoad";


type AuditRow = {
  id: number; user_name: string; action: string; action_label: string; target_type: string; target_label: string; target_id: string;
  changes: Record<string, unknown>; summary: string; created_at: string;
};

export function AuditTab() {
  const q = useLoad<AuditRow[]>("/api/audit/logs");
  if (q.loading) return <Spinner />;
  return (
    <div className="card scroll-x">
      <ErrorBox error={q.error} />
      <table className="table">
        <thead>
          <tr>
            <th>日時</th>
            <th>ユーザー</th>
            <th>操作</th>
            <th>対象</th>
            <th>内容</th>
          </tr>
        </thead>
        <tbody>
          {q.data?.map((r) => (
            <tr key={r.id}>
              <td className="whitespace-nowrap">{fmtDateTime(r.created_at)}</td>
              <td className="whitespace-nowrap">{r.user_name}</td>
              <td className="whitespace-nowrap" title={r.action}>
                {r.action_label || r.action}
              </td>
              <td className="whitespace-nowrap">{r.target_type ? `${r.target_label || r.target_type} #${r.target_id}` : "--"}</td>
              <td className="text-sm" style={{ color: "var(--color-muted)" }} title={JSON.stringify(r.changes)}>
                {r.summary || "--"}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}