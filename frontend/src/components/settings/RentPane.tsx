"use client";

import { useState } from "react";
import { useToast } from "@/components/Toast";
import { ConfirmDialog, ErrorBox, Field, Spinner } from "@/components/ui";
import { api, errorMessage, newIdempotencyKey } from "@/lib/api";
import { yen } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { StoreRents } from "@/lib/types_books";
import { useLoad } from "@/lib/useLoad";
import { SettingsPane } from "./SettingsPanes";

function monthLabel(ym: string): string {
  const [y, m] = ym.split("-").map(Number);
  return `${y}年${m}月`;
}

/** 店舗設定「家賃」: 月額と、何月分からか。月次の損益計算書に日割りで入れる（仕訳は作らない）。変わった月から行が増え、過去の月は変わらない */
export function RentPane({ onDirty }: { onDirty?: (dirty: boolean) => void }) {
  const { can } = useSession();
  const canEdit = can("settings.edit");
  const toast = useToast();
  const q = useLoad<StoreRents>("/api/accounting/rents", [], { refetchOnFocus: false });
  const [amount, setAmount] = useState("");
  const [month, setMonth] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [removing, setRemoving] = useState<StoreRents["rows"][number] | null>(null);
  const from = month ?? q.data?.current_month ?? "";

  async function run(call: () => Promise<StoreRents>, message: string) {
    setBusy(true);
    setError(null);
    try {
      q.setData(await call());
      setAmount("");
      setMonth(null);
      onDirty?.(false);
      toast.show({ message });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
      setRemoving(null);
    }
  }
  const save = () =>
    run(
      () => api<StoreRents>("/api/accounting/rents", { method: "POST", idempotencyKey: newIdempotencyKey(), body: { from_month: from, amount } }),
      `${monthLabel(from)}分からの家賃を保存しました`,
    );

  return (
    <SettingsPane
      title="家賃"
      footer={
        <>
          <span className="text-sm flex-1" style={{ color: error ? "var(--color-danger)" : "var(--color-muted)" }} role={error ? "alert" : undefined}>
            {error ?? (amount ? "まだ保存していません。「決定」で保存します。" : "")}
          </span>
          {canEdit && (
            <button className="btn btn-lg btn-primary" style={{ minWidth: 220 }} disabled={busy || !amount || !from} onClick={save}>
              {busy ? "保存中…" : "決定"}
            </button>
          )}
        </>
      }
    >
      <p style={{ color: "var(--color-muted)" }}>
        「月次損益」の損益計算書に、ここの月額を日割りで入れます（10日までなら 10日分）。帳簿（仕訳）には入らないので、確定申告に使う家賃は今までどおり経費で登録してください。
      </p>
      <ErrorBox error={q.error} onRetry={() => q.reload(false)} />
      {q.loading && <Spinner />}
      {q.data && (
        <>
          <div className="card-2" data-testid="rent-current">
            いまの家賃: <b className="num">{q.data.current_amount === null ? "未設定" : `月額 ${yen(q.data.current_amount)}`}</b>
          </div>
          {canEdit ? (
            <div className="card-2 grid grid-cols-1 lg:grid-cols-2 gap-3">
              <Field label="家賃（月額・税込・円）" hint="共益費や駐車場代も一緒に入れるときは、足した額を入れてください。">
                <input
                  className="input num"
                  inputMode="numeric"
                  value={amount}
                  placeholder="例: 200000"
                  onChange={(e) => {
                    const v = e.target.value.normalize("NFKC").replace(/[^0-9]/g, "");
                    setAmount(v);
                    onDirty?.(v !== "");
                  }}
                />
              </Field>
              <Field label="何月分から" hint="この月より前の月の損益は変わりません。同じ月を入れ直すと、金額を直せます。">
                <input className="input" type="month" value={from} onChange={(e) => setMonth(e.target.value)} />
              </Field>
            </div>
          ) : (
            <p className="badge badge-warn">見るだけです（変更には店舗設定の編集権限が必要です）</p>
          )}
          {q.data.rows.length > 0 && (
            <div className="card-2">
              <h3 className="font-bold mb-1">入れてある家賃</h3>
              <table className="table">
                <tbody>
                  {q.data.rows.map((r) => (
                    <tr key={r.id}>
                      <td>{monthLabel(r.from_month)}分から</td>
                      <td className="text-right num">月額 {yen(r.amount)}</td>
                      <td className="text-right">
                        {canEdit && (
                          <button className="btn btn-sm" disabled={busy} onClick={() => setRemoving(r)}>
                            削除
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
      {removing && (
        <ConfirmDialog
          title="家賃を削除しますか？"
          confirmLabel="削除する"
          danger
          busy={busy}
          message={`${monthLabel(removing.from_month)}分からの 月額 ${yen(removing.amount)} を消します。この月からの損益は、1 つ前に入れた家賃（無ければ家賃なし）になります。`}
          onCancel={() => setRemoving(null)}
          onConfirm={() => run(() => api<StoreRents>(`/api/accounting/rents/${removing.id}`, { method: "DELETE" }), "家賃を削除しました")}
        />
      )}
    </SettingsPane>
  );
}
