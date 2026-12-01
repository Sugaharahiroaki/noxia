"use client";

import { api } from "@/lib/api";
import { yen } from "@/lib/format";
import type { Money } from "@/lib/types";

/**
 * 商品ごとのバック（この商品が入ったら、注文のときに付けたキャストに 1 つにつき ○円／売値の ○%）。商品マスターの編集画面に出す欄。
 * - 中身は /api/staff/product-backs（サーバーが BackRule の店舗共通ルール・対象「商品」に保存する。キャスト個人別のルールはそのまま）。
 * - 見るのは backs.rules.view、変えるのは backs.rules.edit（商品の編集 catalog.edit とは別の権限）。
 * - 金額の計算はしない（入力をそのまま送り、バックの計算はサーバー）。
 * PC の「商品・在庫・棚卸し → 商品マスタ」とタブレットの「POS 設定 → 商品」の両方で使う。
 */

export const PRODUCT_BACKS_URL = "/api/staff/product-backs";

type Mode = "none" | "fixed" | "percent";
export type ProductBackRow = {
  product_id: number;
  mode: Mode;
  value: Money | null;
  rule_id: number | null;
  effective_from: string | null;
  /** 売値そのまま・値引き反映・サービス料なし 以外の条件（「バック設定（詳しく）」で決めたもの）が付いている */
  detailed: boolean;
  /** この商品に個人別のバック（商品・カテゴリなど）が決まっているキャストの人数（個人別が優先） */
  personal_rules: number;
  /** 商品のバックを決めていないときに付く、カテゴリなどの店舗共通のバック */
  fallback: { mode: "fixed" | "percent"; value: Money; label: string; rule_name: string } | null;
};
export type ProductBacksPayload = { business_date: string; backs: ProductBackRow[] };
export type ProductBackDraft = { mode: Mode; value: string };

const trim = (v: Money | null | undefined) => (v === null || v === undefined ? "" : String(Number(v)));

export function backDraftOf(row?: ProductBackRow | null): ProductBackDraft {
  return row && row.mode !== "none" ? { mode: row.mode, value: trim(row.value) } : { mode: "none", value: "" };
}

/** 入力が足りているか（円／% を選んだら数字が要る） */
export function backDraftReady(d: ProductBackDraft): boolean {
  return d.mode === "none" || (d.value.trim() !== "" && Number.isFinite(Number(d.value)));
}

export function backDraftChanged(d: ProductBackDraft, row?: ProductBackRow | null): boolean {
  const cur = backDraftOf(row);
  return d.mode !== cur.mode || (d.mode !== "none" && Number(d.value) !== Number(cur.value));
}

const amountText = (mode: "fixed" | "percent", value: Money) => (mode === "percent" ? `${Number(value)}%` : yen(value));

/** 一覧に出す短い表示（決めていなければ空） */
export function productBackLabel(row?: ProductBackRow | null): string {
  if (!row) return "";
  if (row.mode !== "none" && row.value !== null) return `バック ${amountText(row.mode, row.value)}`;
  return row.fallback ? `バック ${amountText(row.fallback.mode, row.fallback.value)}（${row.fallback.label}）` : "";
}

export async function saveProductBack(productId: number, d: ProductBackDraft): Promise<ProductBacksPayload> {
  return api<ProductBacksPayload>(PRODUCT_BACKS_URL, { method: "PUT", body: { backs: [{ product_id: productId, mode: d.mode, value: d.mode === "none" ? null : d.value.trim() }] } });
}

const MODES: { value: Mode; label: string }[] = [
  { value: "none", label: "決めない" },
  { value: "fixed", label: "金額（円）" },
  { value: "percent", label: "割合（%）" },
];

export function ProductBackField({ draft, onChange, row, canEdit, disabled, large }: { draft: ProductBackDraft; onChange: (d: ProductBackDraft) => void; row?: ProductBackRow | null; canEdit: boolean; disabled?: boolean; large?: boolean }) {
  const off = disabled || !canEdit;
  const h = large ? 52 : 44;
  const muted = { color: "var(--color-muted)" } as const;
  return (
    <div role="group" aria-label="キャストへのバック" data-testid="product-back">
      <span className="label" style={large ? { fontSize: "0.9rem" } : undefined}>
        キャストへのバック（この商品が入ったとき）
      </span>
      <div className="flex flex-wrap items-center gap-2">
        {MODES.map((m) => (
          <button key={m.value} type="button" className={`btn ${draft.mode === m.value ? "btn-primary" : ""}`} style={{ minHeight: h }} disabled={off} aria-pressed={draft.mode === m.value} onClick={() => onChange({ mode: m.value, value: m.value === "none" || m.value !== draft.mode ? "" : draft.value })}>
            {m.label}
          </button>
        ))}
        {draft.mode !== "none" && (
          <span className="flex items-center gap-1.5">
            <input
              className="input num"
              style={{ maxWidth: 140, minHeight: h }}
              inputMode={draft.mode === "percent" ? "decimal" : "numeric"}
              value={draft.value}
              disabled={off}
              placeholder={draft.mode === "percent" ? "例: 10" : "例: 500"}
              onChange={(e) => onChange({ ...draft, value: draft.mode === "percent" ? e.target.value.replace(/[^\d.]/g, "") : e.target.value.replace(/[^\d]/g, "") })}
              aria-label={draft.mode === "percent" ? "バックの割合（%）" : "バックの金額（円）"}
            />
            <span className="font-bold whitespace-nowrap">{draft.mode === "percent" ? "%" : "円"}</span>
          </span>
        )}
      </div>
      <p className="text-xs mt-1" style={muted} data-testid="product-back-hint">
        {draft.mode === "fixed" && "注文のときに付けたキャストに、1 つにつきこの金額が付きます（2 つなら 2 倍）。「この商品だけバックなし」にするなら 0 円。"}
        {draft.mode === "percent" && "注文のときに付けたキャストに、売値（メニューの金額）のこの割合が付きます。会計で値引きをしたときは、その割合だけ下がります。"}
        {draft.mode === "none" && (row?.fallback ? `この商品では決めていません。いまは${row.fallback.label}のバック（${amountText(row.fallback.mode, row.fallback.value)}）が付きます。` : "この商品では決めていません。いまは、この商品が入ってもバックは付きません。")}
      </p>
      {row?.detailed && draft.mode !== "none" && (
        <p className="text-xs" style={muted}>
          計算の細かい条件（基準にする金額・サービス料など）は、「時給・バック・料金 → バック設定（詳しく）」で決めたものを引き継ぎます。
        </p>
      )}
      {!!row?.personal_rules && (
        <p className="text-xs" style={muted}>
          個人別のバック（この商品や、そのカテゴリのもの）が決まっているキャスト（{row.personal_rules} 人）には、そちらが付きます。
        </p>
      )}
      {!canEdit && (
        <p className="text-xs" style={muted}>
          見るだけです（変えるには「バック設定の変更」の権限が必要です）。
        </p>
      )}
    </div>
  );
}
