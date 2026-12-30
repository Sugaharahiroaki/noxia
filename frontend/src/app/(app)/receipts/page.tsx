"use client";

/**
 * 自店舗のレシート（領収書）の登録状況。
 * 「レシートを撮る」でカメラが開き、撮ると AI が勘定科目と税率に分ける。会計を見られる人には科目・税率と、freee 用 CSV のボタンが出る
 * （スタッフには科目・税務情報は出ない）。
 */
import Link from "next/link";
import { useState } from "react";
import { RequireCaps, Tabs } from "@/components/common";
import { ReceiptCameraButton } from "@/components/ReceiptCameraButton";
import { ReceiptCsvExport } from "@/components/ReceiptCsvExport";
import { Empty, ErrorBox, PageHeader, Spinner } from "@/components/ui";
import { fmtDate, fmtDateTime, yen } from "@/lib/format";
import { useSession } from "@/lib/session";
import { accountLinesText } from "@/components/AccountLinesEditor";
import { PAYMENT_METHODS, STATUS_BADGE, statusLabel, taxBreakdownText, type PendingCounts, type Receipt, type ReceiptFull, type ReceiptList } from "@/lib/types_expenses";
import { useLoad } from "@/lib/useLoad";

const TABS = [
  { key: "returned", label: "差戻し" },
  { key: "pending,ocr_running,draft", label: "確認待ち" },
  { key: "approved", label: "仕分け済み" },
  { key: "rejected,voided", label: "却下・取消" },
];

/** 一覧の 1 件。会計を見られる人には承認者向けの項目（科目・税率・仕訳）も返る。 */
type Row = Receipt & Partial<ReceiptFull>;

export default function ReceiptsPage() {
  const { can } = useSession();
  const counts = useLoad<PendingCounts>("/api/expenses/receipts/pending-count", [], { intervalMs: 30000 });
  const [tab, setTab] = useState(TABS[1].key);
  const q = useLoad<ReceiptList<Row>>(`/api/expenses/receipts?status=${tab}&page=1&page_size=100`, [tab], { intervalMs: 30000 });
  const c = counts.data;
  const tabs = TABS.map((t) => ({
    ...t,
    badge: c && t.key !== "approved" ? t.key.split(",").reduce((s, k) => s + (c[k as keyof PendingCounts] ?? 0), 0) : undefined,
    tone: t.key === "returned" ? ("danger" as const) : undefined,
  }));
  return (
    <RequireCaps anyCaps={["expenses.view_store", "accounting.view"]}>
      <PageHeader
        title="レシート・領収書"
        subtitle="撮ると AI が読み取って、そのまま登録します。読み取れなかったもの・決められなかったものだけ「確認待ち」に残ります。"
        actions={
          can("expenses.submit") ? (
            <div className="flex gap-2">
              <Link href="/receipts/new" className="btn btn-lg">
                写真・PDF を選ぶ
              </Link>
              <ReceiptCameraButton className="btn btn-lg btn-primary">📷 レシートを撮る</ReceiptCameraButton>
            </div>
          ) : null
        }
      />
      <div className="mb-3">
        <ReceiptCsvExport onExported={() => q.reload()} />
      </div>
      <Tabs tabs={tabs} value={tab} onChange={setTab} />
      {tab === "rejected,voided" && can("expenses.submit") && (
        <p className="mb-3 text-sm" style={{ color: "var(--color-muted)" }}>
          開いて金額・日付を入れると、撮り直さずにもう一度登録できます。{can("expenses.approve") ? "要らないものは開いて削除できます（PC の「経費・領収書管理」ではまとめて削除できます）。" : ""}
        </p>
      )}
      {q.loading && <Spinner />}
      <ErrorBox error={q.error} onRetry={() => q.reload(false)} />
      {q.data && q.data.items.length === 0 && <Empty>この状態のレシートはありません。</Empty>}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        {q.data?.items.map((r: Row) => {
          const account =
            accountLinesText(r.status === "approved" ? r.account_lines : r.ocr.account_lines) || r.account_name || (r.status !== "approved" ? r.ocr.suggested_account_name : "") || "";
          const tax = taxBreakdownText(r.status === "approved" ? r.approved_tax_breakdown : r.tax_breakdown, yen);
          return (
            <Link key={r.id} href={`/receipts/${r.id}`} className="card block" style={{ borderColor: r.status === "returned" ? "var(--color-danger)" : undefined }}>
              <div className="flex items-center justify-between gap-2">
                <span className="flex items-center gap-1">
                  <span className={STATUS_BADGE[r.status]} style={{ fontSize: "1rem" }}>
                    {statusLabel(r)}
                  </span>
                  {r.journal?.exported_at && <span className="badge">freee 出力済み</span>}
                </span>
                <span className="text-sm" style={{ color: "var(--color-muted)" }}>
                  {r.receipt_date ? fmtDate(r.receipt_date) : "日付なし"}
                </span>
              </div>
              <div className="flex items-end justify-between mt-2">
                <div>
                  <div className="text-lg font-semibold">{r.vendor || "（支払先なし）"}</div>
                  <div className="text-sm" style={{ color: "var(--color-muted)" }}>
                    {PAYMENT_METHODS.find((m) => m.key === r.payment_method)?.label}
                    {r.memo ? ` ・ ${r.memo}` : ""}
                  </div>
                </div>
                <div className="text-2xl font-bold num">{r.total_amount ? yen(r.total_amount) : "—"}</div>
              </div>
              {(account || tax) && (
                <div className="mt-2 text-sm num">
                  {account && <strong>{account}</strong>}
                  {account && r.status !== "approved" ? "（AI の案）" : ""}
                  {account && tax ? " ・ " : ""}
                  {tax}
                </div>
              )}
              {r.status === "pending" && r.auto_note && (
                <p className="mt-1 text-sm" style={{ color: "var(--color-warn)" }}>
                  自動で仕分けできませんでした: {r.auto_note}
                </p>
              )}
              {r.register_wait && (
                <p className="mt-1 text-sm" style={{ color: "var(--color-muted)" }}>
                  開店したときに、レジから引いて帳簿に入れます。
                </p>
              )}
              {r.check_note && (
                <p className="mt-1 text-sm font-semibold" style={{ color: "var(--color-warn)" }}>
                  まだ登録していません: {r.check_note}
                </p>
              )}
              {r.status === "returned" && r.return_reason && (
                <p className="mt-2 font-semibold" style={{ color: "var(--color-danger)" }}>
                  差戻しの理由: {r.return_reason}
                </p>
              )}
              {r.status === "rejected" && r.reject_reason && (
                <p className="mt-2 text-sm" style={{ color: "var(--color-muted)" }}>
                  却下の理由: {r.reject_reason}
                </p>
              )}
              {(r.ocr.status === "failed" || r.ocr.status === "skipped") && r.status !== "approved" && (
                <p className="mt-1 text-sm" style={{ color: "var(--color-muted)" }}>
                  読み取りなし（手入力）
                </p>
              )}
              <div className="text-xs mt-2" style={{ color: "var(--color-muted)" }}>
                {r.submitted_by_name} ・ {fmtDateTime(r.submitted_at ?? r.created_at)}
              </div>
            </Link>
          );
        })}
      </div>
    </RequireCaps>
  );
}
