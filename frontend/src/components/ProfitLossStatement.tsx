"use client";

/**
 * 月次の損益計算書（前日までの概算）。上から 売上 → 仕入れ → 粗利 → 人件費・家賃・外注費・…・減価償却費・雑費 → 利益。
 * 経費の科目は 0 円でも全部並べ、何が入る科目かを横に出す。
 * 金額・割合・日割りはサーバー（accounting/statement.py）が計算したものをそのまま出す。仕訳を作っていなくても出る。
 */
import Link from "next/link";
import { Fragment, useState } from "react";
import { Empty, ErrorBox, Spinner } from "@/components/ui";
import { fmtDate, yen } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { PlStatement, PlStatementRow } from "@/lib/types_books";
import { useLoad } from "@/lib/useLoad";

const HREF_LABEL: Record<string, string> = {
  "/settings/store?s=rent": "家賃の設定を開く",
  "/accounting/expenses": "領収書を開く",
  "/accounting/assets": "固定資産を開く",
  "/closing": "開店・日締め・現金を開く",
  "/employees": "従業員管理を開く",
  "/attendance": "出勤・退勤を開く",
};

function monthDay(iso: string): string {
  const [, m, d] = iso.split("-");
  return `${Number(m)}/${Number(d)}`;
}

function shiftMonth(ym: string, by: number): string {
  const [y, m] = ym.split("-").map(Number);
  const d = new Date(y, m - 1 + by, 1);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

export function ProfitLossStatement({ month, onMonth }: { month: string; onMonth: (ym: string) => void }) {
  const [store, setStore] = useState<number | null>(null);
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const q = useLoad<PlStatement>(`/api/accounting/pl-statement?month=${month}${store ? `&store=${store}` : ""}`);
  const d = q.data;
  return (
    <div className="space-y-3">
      <ErrorBox error={q.error} onRetry={() => q.reload(false)} />
      {q.loading && <Spinner />}
      {d && d.stores.length > 1 && (
        <div className="flex flex-wrap gap-2" role="group" aria-label="店舗">
          {[{ id: null as number | null, name: "全店" }, ...d.stores].map((s) => (
            <button key={s.id ?? "all"} className={`btn btn-sm ${store === s.id ? "btn-primary" : ""}`} aria-pressed={store === s.id} onClick={() => setStore(s.id)}>
              {s.name}
            </button>
          ))}
        </div>
      )}
      {d && d.through === null && (
        <div className="card">
          <Empty>{fmtDate(d.from)} からの分は、まだありません。1 日の営業が終わった翌日から出ます。</Empty>
          <div className="text-center pb-2">
            <button className="btn" onClick={() => onMonth(shiftMonth(month, -1))}>
              前の月を見る
            </button>
          </div>
        </div>
      )}
      {d && d.through !== null && (
        <section className="card" style={{ maxWidth: 960 }} aria-label="損益計算書">
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 mb-2">
            <h2 className="text-lg font-bold">損益計算書</h2>
            <span className="font-semibold num" data-testid="pl-period">
              {monthDay(d.from)} 〜 {monthDay(d.through)}
              {d.through === d.to ? "（1か月分）" : `（前日まで・${d.days}日分）`}
            </span>
            <span className="text-sm" style={{ color: "var(--color-muted)" }}>
              税込の概算。「明細」を押すと、いつ・どこで使ったかが出ます。
            </span>
          </div>
          {d.notes.length > 0 && (
            <ul className="card-2 space-y-1 mb-3 text-sm" style={{ borderColor: "var(--color-warn)" }} data-testid="pl-notes">
              {d.notes.map((n) => (
                <li key={n.code}>
                  {n.text} <NoteLink href={n.href} />
                </li>
              ))}
            </ul>
          )}
          <table className="table">
            <thead>
              <tr>
                <th>項目</th>
                <th className="text-right">金額</th>
                <th className="text-right" style={{ width: 90 }}>
                  売上比
                </th>
              </tr>
            </thead>
            <tbody>
              {d.rows.map((r) => (
                <Row key={r.key} row={r} open={!!open[r.key]} onToggle={() => setOpen((o) => ({ ...o, [r.key]: !o[r.key] }))} />
              ))}
            </tbody>
          </table>
          <p className="text-sm mt-3" style={{ color: "var(--color-muted)" }}>
            人件費は、渡した額ではなく働いた分（時給・送り・バック）です。「11月分」などと書かれた電気代・家賃などは、払った月ではなく、その月に入ります。登録していない経費は入りません。確定申告に使う数字は、下の「帳簿（仕訳）の集計」です。
          </p>
        </section>
      )}
    </div>
  );
}

function NoteLink({ href }: { href: string }) {
  const { can } = useSession();
  if (!href || (href.startsWith("/settings") && !can("settings.view"))) return null;
  return (
    <Link href={href} className="underline whitespace-nowrap">
      {HREF_LABEL[href] ?? "開く"}
    </Link>
  );
}

function Row({ row, open, onToggle }: { row: PlStatementRow; open: boolean; onToggle: () => void }) {
  const total = row.kind !== "item";
  const zero = !total && Number(row.amount) === 0; // 0 円の科目は薄くして、使った科目を目立たせる
  const result = row.kind === "result";
  const negative = row.amount.startsWith("-");
  const hasDetail = row.entries.length > 0;
  const background = result ? "var(--color-panel3)" : total ? "var(--color-panel2)" : undefined;
  const size = result ? "text-2xl" : row.kind === "total" || row.key === "sales" ? "text-lg" : "";
  const color = result ? (negative ? "var(--color-danger)" : "var(--color-ok)") : negative ? "var(--color-danger)" : zero ? "var(--color-muted)" : undefined;
  const label = result && negative ? "損失（概算）" : row.label;
  const hint = row.hint && (
    <span className="text-sm font-normal ml-3" style={{ color: "var(--color-muted)" }}>
      {row.hint}
    </span>
  );
  return (
    <Fragment>
      <tr style={{ background }} data-testid={`pl-${row.key}`}>
        <td className={total || row.key === "sales" ? "font-bold" : ""}>
          {hasDetail ? (
            <button className="text-left w-full" style={{ minHeight: 28 }} onClick={onToggle} aria-expanded={open}>
              <span className={size}>{label}</span>
              <span className="text-sm ml-2 whitespace-nowrap" style={{ color: "var(--color-accent)" }}>
                {open ? "閉じる ▴" : `明細 ${row.entries.length}件 ▾`}
              </span>
              {hint}
            </button>
          ) : (
            <>
              <span className={size}>{label}</span>
              {hint}
            </>
          )}
          {row.subs.length > 0 && (
            <span className="block text-sm font-normal num" style={{ color: "var(--color-muted)" }}>
              {row.subs.map((s) => `${s.label} ${yen(s.amount)}`).join(" ・ ")}
            </span>
          )}
          {(row.note || row.href) && (
            <span className="block text-sm font-normal" style={{ color: "var(--color-muted)" }}>
              {row.note} <NoteLink href={row.href} />
            </span>
          )}
        </td>
        <td className={`text-right num whitespace-nowrap ${total || row.key === "sales" ? "font-bold" : ""} ${size}`} style={{ color }}>
          {yen(row.amount)}
        </td>
        <td className="text-right num whitespace-nowrap" style={{ color: "var(--color-muted)" }}>
          {row.ratio === null ? "—" : `${row.ratio}%`}
        </td>
      </tr>
      {open && hasDetail && (
        <tr>
          <td colSpan={3}>
            <div className="card-2 scroll-x">
              <table className="table text-sm" aria-label={`${row.label}の明細`}>
                <thead>
                  <tr>
                    <th>日付</th>
                    <th>お店・支払先</th>
                    <th>内容</th>
                    <th className="text-right">金額</th>
                  </tr>
                </thead>
                <tbody>
                  {row.entries.map((e, i) => (
                    <tr key={i}>
                      <td className="num whitespace-nowrap">{monthDay(e.date)}</td>
                      <td>
                        {e.vendor || "—"}
                        {e.store && <span className="block text-xs">{e.store}</span>}
                      </td>
                      <td>{e.memo || "—"}</td>
                      <td className="text-right num whitespace-nowrap">{yen(e.amount)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </td>
        </tr>
      )}
    </Fragment>
  );
}
