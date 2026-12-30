"use client";

/**
 * 会計のあとに、付け忘れた呼び・同伴・指名などを付ける（その営業日を締めるまで）。
 * お客様の会計（請求額・支払い・レジ）は変わらない。キャストのバックと集計にだけ入る（計算はサーバー）。
 * 会計完了の画面・会計済みの卓詳細・売上・会計履歴の詳細から開く。バックの金額はこの画面に出さない。
 */
import { useMemo, useRef, useState } from "react";
import { castsFirst, StaffButton } from "@/components/ShiftGuard";
import { ErrorBox, Modal, Spinner } from "@/components/ui";
import { api, ApiError, errorMessage, newIdempotencyKey } from "@/lib/api";
import { FEE_FIELD, FEE_LABELS, enabledFeeKinds, type FeeKind } from "@/lib/feeKinds";
import { yen } from "@/lib/format";
import { useTx } from "@/lib/terms";
import type { Employee, Money, StoreSettings } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";

type FeeLines = {
  checkout_id: number;
  table_name: string;
  total: Money;
  /** まだ付け外しできるか（会計が有効で、営業日を締めていない） */
  editable: boolean;
  lines: { id: number; kind: FeeKind; name: string; casts: string[]; after_checkout: boolean }[];
};
type FeeResult = FeeLines & { line_id: number; already_paid: string[] };

export function AfterCheckoutFeeButton({ checkoutId, className = "btn btn-xl", onChanged }: { checkoutId: number; className?: string; onChanged?: () => void }) {
  const tx = useTx();
  const settings = useLoad<StoreSettings>("/api/store/settings", [], { refetchOnFocus: false });
  const [open, setOpen] = useState(false);
  const kinds = enabledFeeKinds(settings.data);
  if (!settings.data || kinds.length === 0) return null;
  return (
    <>
      <button className={className} onClick={() => setOpen(true)} data-testid="after-checkout-fee">
        ＋ {kinds.slice(0, 2).map((k) => tx(FEE_LABELS[k])).join("・")}
        {kinds.length > 2 && "など"}を付ける
      </button>
      {open && <AfterCheckoutFeeDialog checkoutId={checkoutId} settings={settings.data} kinds={kinds} onClose={() => setOpen(false)} onChanged={onChanged} />}
    </>
  );
}

function AfterCheckoutFeeDialog({
  checkoutId,
  settings,
  kinds,
  onClose,
  onChanged,
}: {
  checkoutId: number;
  settings: StoreSettings;
  kinds: FeeKind[];
  onClose: () => void;
  onChanged?: () => void;
}) {
  const tx = useTx();
  const url = `/api/checkouts/${checkoutId}/fee-lines`;
  const q = useLoad<FeeLines>(url, [], { refetchOnFocus: false });
  const employees = useLoad<Employee[]>("/api/staff/employees?active=1", [], { refetchOnFocus: false });
  const casts = useMemo(() => castsFirst(employees.data ?? []), [employees.data]);
  const [kind, setKind] = useState<FeeKind>(kinds[0]);
  const [emp, setEmp] = useState<Employee | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const [paid, setPaid] = useState<string[]>([]);
  const idem = useRef(newIdempotencyKey());

  const label = tx(FEE_LABELS[kind]);
  const fee = settings[FEE_FIELD[kind]] ?? null;
  const locked = q.data ? !q.data.editable : false;

  function pick(k: FeeKind, e: Employee | null) {
    setKind(k);
    setEmp(e);
    setError(null);
    setDone(null);
    idem.current = newIdempotencyKey();
  }

  async function send(path: string, body: Record<string, unknown>, message: string) {
    setBusy(true);
    setError(null);
    setDone(null);
    try {
      const r = await api<FeeResult>(path, { method: "POST", idempotencyKey: idem.current, body });
      idem.current = newIdempotencyKey();
      q.setData(r);
      setPaid(r.already_paid);
      setDone(message);
      setEmp(null);
      onChanged?.();
    } catch (e) {
      setError(errorMessage(e));
      // 通信が切れた・処理中のときは同じキーで送り直す（二重に付けない）
      if (!(e instanceof ApiError && (e.code === "network" || e.code === "in_progress"))) idem.current = newIdempotencyKey();
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal
      title={`${q.data ? `${q.data.table_name} ` : ""}会計のあとに付ける`}
      wide
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            閉じる
          </button>
          <button
            className="btn btn-xl btn-primary"
            disabled={!emp || busy || !q.data || locked || fee === null}
            onClick={() => emp && send(url, { kind, employee_id: emp.id }, `${emp.display_name}の${label}を付けました`)}
            data-testid="after-fee-submit"
          >
            {busy ? "処理中…" : emp ? `${emp.display_name}の${label}を付ける` : `誰の${label}か選んでください`}
          </button>
        </>
      }
    >
      <ErrorBox error={q.error || employees.error} onRetry={() => { q.reload(false); employees.reload(false); }} />
      {q.loading && <Spinner label="会計を読み込み中…" />}
      {q.data && (
        <div className="space-y-3">
          <p className="text-base" data-testid="after-fee-note">
            お客様のお会計（<strong className="num">{yen(q.data.total)}</strong>）は変わりません。キャストのバックと集計にだけ入ります。
          </p>

          {q.data.lines.length > 0 && (
            <div className="flex flex-wrap items-center gap-2" aria-label="この会計に付いているもの">
              <span className="text-sm" style={{ color: "var(--color-muted)" }}>
                付いているもの
              </span>
              {q.data.lines.map((l) => (
                <span key={l.id} className="card-2 flex items-center gap-2" style={{ padding: "0.25rem 0.6rem" }} data-testid={`fee-line-${l.id}`}>
                  <span>
                    {tx(FEE_LABELS[l.kind])} <strong>{l.casts.join("・") || l.name}</strong>
                  </span>
                  {l.after_checkout && !locked && (
                    <button
                      className="btn btn-sm"
                      disabled={busy}
                      onClick={() => {
                        idem.current = newIdempotencyKey();
                        send(`${url}/${l.id}/cancel`, {}, `${l.casts.join("・")}の${tx(FEE_LABELS[l.kind])}を外しました`);
                      }}
                      aria-label={`${l.casts.join("・")}の${tx(FEE_LABELS[l.kind])}を外す`}
                    >
                      外す
                    </button>
                  )}
                </span>
              ))}
            </div>
          )}

          {done && (
            <p className="text-lg font-bold" role="status" style={{ color: "var(--color-ok)" }}>
              ✓ {done}
            </p>
          )}
          {paid.length > 0 && (
            <p className="text-base font-bold" style={{ color: "var(--color-warn)" }} data-testid="after-fee-paid">
              {paid.join("・")}さんは、この日のお渡しが済んでいます。バックが変わったので「給与・支払い」で確かめてください。
            </p>
          )}
          {error && (
            <p className="text-lg font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
              {error}
            </p>
          )}

          {locked ? (
            <p className="text-lg font-bold" style={{ color: "var(--color-warn)" }} data-testid="after-fee-locked">
              この営業日は締めてあるので、付けられません。付けるときは「開店・日締め・現金」でその営業日を再開してください。
            </p>
          ) : (
            <>
              <div className="flex flex-wrap gap-2" role="group" aria-label="付けるもの">
                {kinds.map((k) => (
                  <button key={k} className={`btn btn-lg ${kind === k ? "btn-primary" : ""}`} aria-pressed={kind === k} disabled={busy} onClick={() => pick(k, emp)} data-testid={`after-fee-${k}`}>
                    {tx(FEE_LABELS[k])}
                  </button>
                ))}
              </div>
              {fee === null ? (
                <p className="text-lg font-bold" style={{ color: "var(--color-danger)" }}>
                  {label}の料金が店舗設定で未設定です。設定してから付けてください。
                </p>
              ) : (
                <>
                  {Number(fee) > 0 && (
                    <p className="text-sm" style={{ color: "var(--color-muted)" }}>
                      {label}の料金（{yen(fee)}）はお客様に請求しません。料金もいただくときは、売上・会計履歴の「会計を取消 → 打ち間違い（会計し直す）」から会計し直してください。
                    </p>
                  )}
                  <div className="grid grid-cols-3 md:grid-cols-5 gap-2">
                    {casts.map((e) => (
                      <StaffButton key={e.id} e={e} selected={emp?.id === e.id} onClick={() => !busy && pick(kind, e)} />
                    ))}
                  </div>
                </>
              )}
            </>
          )}
        </div>
      )}
    </Modal>
  );
}
