"use client";

/**
 * レシート（領収書）から作った仕訳を、ボタン 1 つで freee 取込用 CSV に出す。
 * 出力済みの印は「freee 連携」の全部の仕訳の CSV と同じものなので、ここで出したレシートは向こうの「未出力」には出ない（逆も同じ）。
 * 会計を見られる人（accounting.view）にだけ出る。
 * 出力済みの分は「出力済みの分をもう一度出す」で、月を選んで何回でも出し直せる（その月のレシートを、出力済みも含めて全部）。
 */
import Link from "next/link";
import { useState } from "react";
import { useToast } from "@/components/Toast";
import { ErrorBox } from "@/components/ui";
import { api, downloadFile, newIdempotencyKey } from "@/lib/api";
import { monthRange, thisMonth } from "@/lib/accounting";
import { fmtDate, fmtDateTime } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { FreeeCsvStatus } from "@/lib/types_expenses";
import { useLoad } from "@/lib/useLoad";

/** CSV に出した後で取り消した仕訳のお知らせ（freee に残っているので、freee 側でも消してもらう）。 */
export function FreeeVoidedNotice({ voided, onCleared }: { voided: FreeeCsvStatus["voided"]; onCleared: () => Promise<unknown> | void }) {
  const { can } = useSession();
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  if (!voided.length) return null;
  return (
    <div className="card-2 space-y-2" style={{ borderColor: "var(--color-danger)" }} data-testid="freee-voided">
      <p className="font-semibold" style={{ color: "var(--color-danger)" }}>
        CSV に出した後で取り消した仕訳が {voided.length} 件あります。freee に取り込み済みなら、freee 側で次の伝票番号の仕訳を消してください。
      </p>
      <ul className="text-sm space-y-1">
        {voided.map((v) => (
          <li key={v.id}>
            伝票番号 <strong className="num">{v.id}</strong>（{fmtDate(v.issue_date)} {v.description}）
          </li>
        ))}
      </ul>
      <ErrorBox error={err} />
      {can("accounting.freee") && (
        <button
          className="btn btn-sm"
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            setErr(null);
            try {
              await api("/api/accounting/freee/csv-voided-ack", { method: "POST", idempotencyKey: newIdempotencyKey(), body: { journal_ids: voided.map((v) => v.id) } });
              toast.show({ message: "お知らせを消しました" });
              await onCleared();
            } catch (e) {
              setErr(e);
            } finally {
              setBusy(false);
            }
          }}
        >
          freee 側で消した（まだ取り込んでいなかった）ので、このお知らせを消す
        </button>
      )}
    </div>
  );
}

export function ReceiptCsvExport({ showVoided = true, onExported }: { showVoided?: boolean; onExported?: () => void }) {
  const { can } = useSession();
  const toast = useToast();
  const allowed = can("accounting.view");
  const st = useLoad<FreeeCsvStatus>(allowed ? "/api/accounting/freee/csv-status?scope=receipts" : null, [allowed], { intervalMs: 60000 });
  const [sjis, setSjis] = useState(true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  // 出し直し（出力済みも含めて、選んだ月のレシートを全部）
  const [again, setAgain] = useState(false);
  const [month, setMonth] = useState(thisMonth());
  const range = /^\d{4}-\d{2}$/.test(month) ? monthRange(month) : null;
  const ag = useLoad<FreeeCsvStatus>(allowed && again && range ? `/api/accounting/freee/csv-status?scope=receipts&from=${range.from}&to=${range.to}` : null, [allowed, again, month]);
  if (!allowed) return null;
  const d = st.data;
  const count = d?.new ?? 0;
  const a = again && range ? ag.data : null;

  async function dlAgain() {
    if (!range || !a) return;
    setBusy(true);
    setErr(null);
    try {
      const mark = can("accounting.freee");
      await downloadFile(`/api/accounting/freee.csv?scope=receipts&from=${range.from}&to=${range.to}${sjis ? "&encoding=sjis" : ""}${mark ? "" : "&mark=0"}`);
      toast.show({ message: `${month.replace("-", "年")}月のレシート ${a.total} 件を、もう一度 freee 用 CSV に出しました` });
      await Promise.all([st.reload(), ag.reload()]);
      onExported?.();
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(false);
    }
  }

  async function dl() {
    setBusy(true);
    setErr(null);
    try {
      const mark = can("accounting.freee");
      await downloadFile(`/api/accounting/freee.csv?scope=receipts&only_new=1${sjis ? "&encoding=sjis" : ""}${mark ? "" : "&mark=0"}`);
      toast.show({ message: mark ? `レシート ${count} 件を freee 用 CSV に出しました（出力済みにしました）` : "レシートを freee 用 CSV に出しました" });
      await st.reload();
      onExported?.();
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card space-y-2" data-testid="receipt-csv">
      <div className="flex flex-wrap items-center gap-3">
        <div className="mr-auto">
          <h2 className="text-lg font-bold">freee 用 CSV（レシート）</h2>
          <p className="text-sm" style={{ color: "var(--color-muted)" }}>
            帳簿に入ったレシートのうち、まだ出していない分を 1 つの CSV にします（勘定科目・税率ごとの行）。
            {d?.last_exported_at ? ` 最後に出力: ${fmtDateTime(d.last_exported_at)}` : ""}
          </p>
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={sjis} onChange={(e) => setSjis(e.target.checked)} />
          Windows 向け（Shift-JIS）
        </label>
        <button className="btn btn-lg btn-primary" disabled={busy || !d || count === 0} onClick={dl}>
          {busy ? "出力中…" : `CSV を出力（${count} 件）`}
        </button>
      </div>
      <ErrorBox error={st.error || err} onRetry={() => st.reload(false)} />
      {d && d.changed > 0 && (
        <p className="badge badge-warn" style={{ whiteSpace: "normal" }}>
          このうち {d.changed} 件は、前に出した後で内容を訂正したレシートです。freee に取り込み済みなら、freee 側の元の仕訳（同じ伝票番号）を消してから取り込んでください。
        </p>
      )}
      <details className="card-2 text-sm" open={again} onToggle={(e) => setAgain((e.currentTarget as HTMLDetailsElement).open)} data-testid="receipt-csv-again">
        <summary className="cursor-pointer font-semibold">出力済みの分をもう一度出す</summary>
        <div className="mt-2 space-y-2">
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-2">
              レシートの日付の月
              <input className="input" style={{ width: 180 }} type="month" value={month} onChange={(e) => setMonth(e.target.value)} />
            </label>
            <span className="mr-auto" style={{ color: "var(--color-muted)" }}>
              {a ? `この月のレシート ${a.total} 件（うち、まだ出していない分 ${a.new} 件）` : ag.loading ? "数えています…" : ""}
            </span>
            <button className="btn" disabled={busy || !a || a.total === 0} onClick={dlAgain}>
              {busy ? "出力中…" : `この月の分を全部出力（${a?.total ?? 0} 件）`}
            </button>
          </div>
          <ErrorBox error={ag.error} onRetry={() => ag.reload(false)} />
          <p className="text-xs" style={{ color: "var(--color-muted)" }}>
            何回でも出せます。出力済みのレシートも入るので、freee に取り込み済みの分をもう一度取り込むと 2 重になります。取り込み直すときは、freee 側で前の仕訳（同じ伝票番号）を消してからにしてください。
          </p>
        </div>
      </details>
      {d && showVoided && <FreeeVoidedNotice voided={d.voided} onCleared={() => st.reload()} />}
      <p className="text-xs" style={{ color: "var(--color-muted)" }}>
        取り込み方は <Link href="/accounting/freee" className="underline">freee 連携</Link> の「freee での取り込み方」と同じです（振替伝票 → インポート → 他社会計ソフトインポート）。
        ここで出したレシートは、freee 連携の「未出力の仕訳だけ」の CSV にはもう出ません（同じレシートが 2 回入りません）。
      </p>
    </div>
  );
}
