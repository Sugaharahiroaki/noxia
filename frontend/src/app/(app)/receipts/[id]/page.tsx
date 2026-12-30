"use client";

/** 領収書 1 件（スタッフ）: 原本と内容。差戻し・下書き・却下・取消なら、直してもう一度登録できる。却下・取消は、承認できる人なら消せる。 */
import { useParams, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { FieldErrors, ReasonPicker, RequireCaps } from "@/components/common";
import { FileViewer } from "@/components/FileViewer";
import { useToast } from "@/components/Toast";
import { ConfirmDialog, ErrorBox, Field, PageHeader, Spinner } from "@/components/ui";
import { api, ApiError, newIdempotencyKey } from "@/lib/api";
import { fmtDateTime, yen } from "@/lib/format";
import { DELETE_CONFIRM, PAYMENT_METHODS, STATUS_BADGE, restoredMessage, statusLabel, type Receipt, type ReceiptEvent, type ReceiptFull, type ReceiptPaymentMethod } from "@/lib/types_expenses";
import { useSession } from "@/lib/session";
import { useLoad } from "@/lib/useLoad";

export default function ReceiptDetailPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const toast = useToast();
  const { can } = useSession();
  const q = useLoad<Receipt & Partial<ReceiptFull>>(`/api/expenses/receipts/${id}`, [id]);
  const events = useLoad<ReceiptEvent[]>(`/api/expenses/receipts/${id}/events`, [id]);
  const [form, setForm] = useState<{ receipt_date: string; total_amount: string; vendor: string; payment_method: ReceiptPaymentMethod; memo: string } | null>(null);
  const [err, setErr] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [confirmVoid, setConfirmVoid] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);

  useEffect(() => {
    const r = q.data;
    if (r && !form && r.can_restore) {
      // 却下・取消: 帳簿に入れてから取り消したものは、入れていた金額・日付から始める
      const amount = r.approved_amount ?? r.total_amount;
      setForm({
        receipt_date: r.approved_date ?? r.receipt_date ?? "",
        total_amount: amount ? String(Math.round(Number(amount))) : "",
        vendor: r.approved_vendor || r.vendor,
        payment_method: (r.approved_payment_method as ReceiptPaymentMethod) || r.payment_method,
        memo: r.memo,
      });
    } else if (r && !form) {
      setForm({ receipt_date: r.receipt_date ?? "", total_amount: r.total_amount ? String(Math.round(Number(r.total_amount))) : "", vendor: r.vendor, payment_method: r.payment_method, memo: r.memo });
    }
  }, [q.data, form]);

  if (q.loading) return <Spinner />;
  if (q.error) return <ErrorBox error={q.error} onRetry={() => q.reload(false)} />;
  const r = q.data;
  if (!r || !form) return null;
  const canApprove = can("expenses.approve");
  const canRestore = r.can_restore && can("expenses.submit");
  const editable = r.can_edit || canRestore;
  // 品目ごとに科目を分けた行（承認できる人にだけ返る）。帳簿に入っていればその行、まだなら AI の案
  const splitLines = (r.status === "approved" ? r.account_lines : r.ocr.account_lines) ?? [];

  async function save(andSubmit: boolean) {
    if (!r || !form) return;
    setBusy(true);
    setErr(null);
    try {
      const r1 = await api<Receipt>(`/api/expenses/receipts/${r.id}`, { method: "PATCH", body: { ...form, version: r.version } });
      if (andSubmit) {
        const r2 = await api<Receipt>(`/api/expenses/receipts/${r.id}/submit`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { version: r1.version } });
        toast.show({ message: r2.status === "approved" ? "登録しました（帳簿に入れました）" : "登録しました（確認待ち）" });
        router.replace("/receipts");
        return;
      }
      toast.show({ message: "保存しました" });
      await q.reload();
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(false);
    }
  }

  /** 却下・取消から、直した内容でもう一度登録する */
  async function restore() {
    if (!r || !form) return;
    setBusy(true);
    setErr(null);
    try {
      const r2 = await api<Receipt>(`/api/expenses/receipts/${r.id}/restore`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { ...form, version: r.version } });
      toast.show({ message: restoredMessage(r2) });
      router.replace("/receipts");
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    if (!r) return;
    setBusy(true);
    setErr(null);
    try {
      await api(`/api/expenses/receipts/${r.id}/delete`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: {} });
      toast.show({ message: "削除しました" });
      router.replace("/receipts");
    } catch (e) {
      setErr(e);
      setConfirmDelete(false);
    } finally {
      setBusy(false);
    }
  }

  return (
    <RequireCaps anyCaps={["expenses.view_store", "accounting.view"]}>
      <PageHeader
        title={`領収書 ${r.vendor || ""}`}
        subtitle={
          <span className="flex items-center gap-2">
            <span className={STATUS_BADGE[r.status]}>{statusLabel(r)}</span>
            <span>{r.store_name}</span>
          </span>
        }
        actions={
          <button className="btn" onClick={() => router.push("/receipts")}>
            一覧へ
          </button>
        }
      />
      <ErrorBox error={err} />
      {err instanceof ApiError && err.details ? <FieldErrors details={err.details} /> : null}
      {r.status === "returned" && (
        <div className="card mb-3" style={{ borderColor: "var(--color-danger)" }}>
          <p className="font-bold text-lg" style={{ color: "var(--color-danger)" }}>
            差し戻されました: {r.return_reason}
          </p>
          <p className="text-sm">内容を直して「もう一度登録する」を押してください。</p>
        </div>
      )}
      {r.can_restore && (
        <div className="card mb-3" data-testid="receipt-closed">
          <p className="font-bold text-lg">{r.status === "rejected" ? `却下した領収書です${r.reject_reason ? `（理由: ${r.reject_reason}）` : ""}` : "取り消した領収書です"}</p>
          {canRestore && <p className="text-sm">登録するときは、金額・日付・支払方法を入れて「もう一度登録する」を押してください。撮り直しは要りません。</p>}
          {canRestore && (r.duplicate_candidates?.length ?? 0) > 0 && (
            <p className="text-sm font-semibold" style={{ color: "var(--color-warn)" }}>
              同じ領収書がもう登録されている可能性があります（{r.duplicate_candidates!.map((c) => `#${c.receipt_id} ${c.vendor} ${c.amount ? yen(c.amount) : ""}`).join("、")}）。
            </p>
          )}
        </div>
      )}
      <div className="grid lg:grid-cols-2 gap-4">
        <FileViewer path={`/api/expenses/receipts/${r.id}/file?inline=1`} name={r.file_name} />
        <div className="space-y-3">
          {r.check_note && (
            <p className="badge badge-warn" style={{ whiteSpace: "normal" }}>
              まだ登録していません: {r.check_note} 内容を確かめて「登録する」を押してください。
            </p>
          )}
          {r.ocr.warnings.map((w) => (
            <p key={w.code} className="badge badge-warn">
              {w.message}
            </p>
          ))}
          <Field label="金額（税込）">
            <input className="input input-lg" inputMode="numeric" value={form.total_amount} disabled={!editable} onChange={(e) => setForm({ ...form, total_amount: e.target.value.replace(/[^\d]/g, "") })} />
          </Field>
          <Field label="日付">
            <input type="date" className="input" value={form.receipt_date} disabled={!editable} onChange={(e) => setForm({ ...form, receipt_date: e.target.value })} />
          </Field>
          <Field label="支払先">
            <input className="input" value={form.vendor} disabled={!editable} onChange={(e) => setForm({ ...form, vendor: e.target.value })} />
          </Field>
          <Field label="支払方法">
            <div className="grid grid-cols-2 gap-2">
              {PAYMENT_METHODS.map((m) => (
                <button key={m.key} type="button" className={`btn ${form.payment_method === m.key ? "btn-primary" : ""}`} disabled={!editable} onClick={() => setForm({ ...form, payment_method: m.key })}>
                  {m.label}
                </button>
              ))}
            </div>
          </Field>
          <Field label="メモ">
            {editable ? (
              <ReasonPicker options={["氷・レモン・割り物", "お菓子・乾き物", "備品・消耗品", "お酒の仕入", "タクシー・交通費"]} value={form.memo} onChange={(v) => setForm({ ...form, memo: v })} />
            ) : (
              <div className="card-2">{r.memo || "—"}</div>
            )}
          </Field>
          {(r.tax_breakdown.length > 0 || r.account_name || r.ocr.suggested_account_name || splitLines.length > 0) && (
            <div className="card-2">
              <div className="label">{r.auto_approved ? "AI の仕分け（このまま帳簿に入っています）" : "勘定科目・税率の内訳"}</div>
              {splitLines.map((x, i) => (
                <div key={i} className="flex justify-between gap-2">
                  <span>
                    {x.account_name || x.account}
                    {r.status !== "approved" ? "（AI の案）" : ""}
                    {x.items ? <span style={{ color: "var(--color-muted)" }}> {x.items}</span> : null}
                    {x.rate ? <span style={{ color: "var(--color-muted)" }}> {Number(x.rate) === 0 ? "対象外" : `${x.rate}%`}</span> : null}
                  </span>
                  <strong className="num">{yen(x.amount)}</strong>
                </div>
              ))}
              {!splitLines.length && (r.account_name || r.ocr.suggested_account_name) && (
                <div className="flex justify-between">
                  <span>勘定科目{r.status !== "approved" ? "（AI の案）" : ""}</span>
                  <strong>{r.account_name || r.ocr.suggested_account_name}</strong>
                </div>
              )}
              {(r.status === "approved" && r.approved_tax_breakdown?.length ? r.approved_tax_breakdown : r.tax_breakdown).map((b, i) => (
                <div key={i} className="flex justify-between num">
                  <span>{Number(b.rate) === 0 ? "税の対象外" : `${b.rate}% 対象`}</span>
                  <span>{yen(b.taxable_incl)}</span>
                </div>
              ))}
              {r.journal?.exported_at && <div className="text-sm mt-1" style={{ color: "var(--color-muted)" }}>freee 用 CSV に出力済み（伝票番号 {r.journal.journal_id}）</div>}
            </div>
          )}
          {r.status === "pending" && r.auto_note && (
            <p className="badge badge-warn" style={{ whiteSpace: "normal" }}>
              自動で仕分けできなかったので、オーナー・経理の確認待ちです: {r.auto_note}
            </p>
          )}
          {!r.can_edit && r.status === "approved" && r.can_void && (
            <button className="btn btn-ghost w-full" disabled={busy} onClick={() => setConfirmVoid(true)}>
              この登録を取り消す（帳簿からも外します）
            </button>
          )}
          {r.can_edit && r.status === "pending" && (
            // 確認待ち = もう登録済み。登録し直しはできない（サーバーが断る）ので、直すのは保存だけ。帳簿に入れるのは承認
            <div className="grid gap-3 pt-2" data-testid="receipt-pending-actions">
              <p className="card-2 text-sm">{r.register_wait ? "登録済みです。開店したときに、レジから引いて帳簿に入れます。" : "登録済みです。オーナー・経理が「経費・領収書管理」で承認すると帳簿に入ります。"}</p>
              {canApprove && (
                <button className="btn btn-lg btn-primary" disabled={busy} onClick={() => router.push("/accounting/expenses")}>
                  経費・領収書管理で承認する
                </button>
              )}
              <button className="btn btn-lg" disabled={busy || !form.total_amount || !form.receipt_date} onClick={() => save(false)}>
                直した内容を保存する
              </button>
              <button className="btn btn-ghost" disabled={busy} onClick={() => setConfirmVoid(true)}>
                この登録を取り消す
              </button>
            </div>
          )}
          {r.can_edit && r.status !== "pending" && (
            <div className="grid grid-cols-2 gap-3 pt-2">
              <button className="btn btn-lg" disabled={busy} onClick={() => save(false)}>
                保存だけ
              </button>
              <button className="btn btn-lg btn-primary" disabled={busy || !form.total_amount || !form.receipt_date} onClick={() => save(true)}>
                {r.status === "returned" ? "もう一度登録する" : "登録する"}
              </button>
              <button className="btn btn-ghost col-span-2" disabled={busy} onClick={() => setConfirmVoid(true)}>
                この登録を取り消す
              </button>
            </div>
          )}
          {canRestore && (
            <div className="grid grid-cols-2 gap-3 pt-2">
              <button className="btn btn-lg btn-primary col-span-2" disabled={busy || !form.total_amount || !form.receipt_date} onClick={restore}>
                もう一度登録する
              </button>
              {canApprove && (
                <button className="btn btn-danger col-span-2" disabled={busy} onClick={() => setConfirmDelete(true)}>
                  この領収書を削除する
                </button>
              )}
            </div>
          )}
          <div className="card-2">
            <div className="label">履歴</div>
            <ul className="text-sm space-y-1">
              {(events.data ?? []).map((e) => (
                <li key={e.id}>
                  {fmtDateTime(e.at)} {EVENT_LABELS[e.action] ?? e.action} {e.actor_name}
                  {e.reason ? ` — ${e.reason}` : ""}
                </li>
              ))}
            </ul>
          </div>
        </div>
      </div>
      {confirmDelete && (
        <ConfirmDialog title="この領収書を削除しますか" message={DELETE_CONFIRM} confirmLabel="削除する" danger busy={busy} onCancel={() => setConfirmDelete(false)} onConfirm={remove} />
      )}
      {confirmVoid && (
        <ConfirmDialog
          title="この登録を取り消しますか"
          message={r.status === "approved" ? "帳簿に入れた内容（レジの出金・経費）も取り消します。撮り直すときは新しく登録してください。" : "取り消した領収書は帳簿に入りません。撮り直すときは新しく登録してください。"}
          confirmLabel="取り消す"
          danger
          busy={busy}
          onCancel={() => setConfirmVoid(false)}
          onConfirm={async () => {
            setBusy(true);
            try {
              await api(`/api/expenses/receipts/${r.id}/void`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { reason: "登録者による取消" } });
              toast.show({ message: "取り消しました", tone: "info" });
              router.replace("/receipts");
            } catch (e) {
              setErr(e);
              setConfirmVoid(false);
            } finally {
              setBusy(false);
            }
          }}
        />
      )}
    </RequireCaps>
  );
}

const EVENT_LABELS: Record<string, string> = {
  create: "撮影・登録開始",
  ocr_done: "AI 読取",
  ocr_failed: "AI 読取に失敗",
  ocr_skipped: "AI 読取なし",
  edit: "内容を変更",
  submit: "登録",
  resubmit: "再登録",
  approve: "承認",
  auto_approve: "AI の仕分けで帳簿に入れた",
  register_take: "開店したレジから出金",
  auto_hold: "読み取れない・疑わしいため未登録",
  auto_skip: "自動では仕分けできず確認待ち",
  return: "差戻し",
  reject: "却下",
  void: "取消",
  correct: "承認後の訂正",
  restore: "却下・取消からもう一度登録",
  delete: "一覧から削除",
};
