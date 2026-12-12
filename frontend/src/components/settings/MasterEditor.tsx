"use client";

import { Fragment, useEffect, useMemo, useState } from "react";
import { PRODUCT_BACKS_URL, ProductBackField, backDraftChanged, backDraftOf, backDraftReady, productBackLabel, saveProductBack, type ProductBackDraft, type ProductBacksPayload } from "@/components/ProductBack";
import { useToast } from "@/components/Toast";
import { ConfirmDialog, Empty, ErrorBox, Spinner } from "@/components/ui";
import { api, errorMessage, newIdempotencyKey } from "@/lib/api";
import { yen } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { Category } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";

/**
 * 店舗設定の「一覧 ＋ 詳細」の部品（卓・セット構成・カテゴリー・商品・タグ）と、項目 1 つ分の入力欄（FieldInput）。
 * 中央＝一覧・検索・追加｜右＝詳細。既存の API（store/tables・courses・categories・products・tags）につなぐ。
 * 読むのは settings.view、書くのは catalog.edit。
 * 商品には「キャストへのバック」（この商品が入ったら 1 つにつき ○円／売値の ○%）の欄も出す。バックの中身は staff/product-backs で、
 * 見るのは backs.rules.view、変えるのは backs.rules.edit（タブレットでは権限の表の「バック設定の変更」）。
 */

export type Row = Record<string, unknown> & { id?: number };
export type Option = { value: string; label: string };
export type FieldSpec = {
  key: string;
  label: string;
  /** segment = 選択肢を横に並べたボタン（2〜5 個のとき。タブレットで選びやすい） */
  type: "text" | "textarea" | "time" | "int" | "money" | "moneyOrNull" | "minutesOrUnlimited" | "select" | "segment" | "toggle" | "color" | "extOptions" | "readonly";
  options?: Option[] | ((ctx: Ctx) => Option[]);
  hint?: string;
  /** 空欄のときの表示（既定: moneyOrNull は「未設定」） */
  placeholder?: string;
  required?: boolean;
  format?: (row: Row) => string;
  /** 空欄のときは送らない（サーバーの既定のまま・今の値のまま） */
  omitEmpty?: boolean;
  /** select・segment の値を数として送る */
  numeric?: boolean;
  /** 出す条件（ほかの項目の値で出し分ける） */
  showIf?: (row: Row) => boolean;
  /** 2 列の入力欄で横いっぱいに使う */
  wide?: boolean;
  testId?: string;
};
export type Ctx = { categories: Category[] };
export type MasterSection = {
  kind: "master";
  key: string;
  label: string;
  endpoint: string;
  itemLabel: string;
  title: (r: Row) => string;
  sub: (r: Row, ctx: Ctx) => string;
  swatch?: (r: Row) => string;
  fields: FieldSpec[];
  defaults: Row;
  copy?: boolean;
  /**
   * 削除できる（セット構成）。一覧の行の in_use が true（過去の伝票で使った）のものは削除できないので、
   * 代わりに「非表示にする」（is_active を false）／「表示に戻す」を出す
   */
  deletable?: boolean;
};

const COLORS = ["", "#d9534f", "#e8801a", "#c9a227", "#1a8a52", "#1f6fd0", "#6f42c1", "#8a6d3b", "#555555"];
const CATEGORY_KINDS: Option[] = [
  { value: "drink", label: "ドリンク" },
  { value: "cast_drink", label: "キャストドリンク" },
  { value: "bottle", label: "ボトル" },
  { value: "shot", label: "ショット" },
  { value: "food", label: "フード" },
  { value: "other", label: "その他" },
];
const STOCK_LABEL: Record<string, string> = { none: "在庫を管理しない", bottle: "本数で管理", shot: "ショット販売（容量から計算）" };
const active = (r: Row) => (r.is_active === false ? "（非表示）" : "");

export const MASTER_SECTIONS: MasterSection[] = [
  {
    kind: "master",
    key: "tables",
    label: "テーブル",
    endpoint: "/api/store/tables",
    itemLabel: "テーブル",
    title: (r) => `${r.name}${active(r)}`,
    sub: (r) => [r.kind || "区分なし", `定員 ${r.capacity}`, `並び順 ${r.sort_order}`].join(" ・ "),
    swatch: (r) => String(r.color ?? ""),
    defaults: { name: "", capacity: 4, sort_order: 0, is_active: true, color: "", kind: "" },
    fields: [
      { key: "name", label: "テーブル名", type: "text", required: true },
      { key: "is_active", label: "ホールに表示する", type: "toggle" },
      { key: "color", label: "色（卓カードの上の帯）", type: "color" },
      { key: "kind", label: "区分（営業枠。例: BOX・カウンター）", type: "text", hint: "同じ区分の卓がホールでまとまって並びます。" },
      { key: "sort_order", label: "並び順（小さい順）", type: "int" },
      { key: "capacity", label: "定員", type: "int" },
    ],
  },
  {
    kind: "master",
    key: "courses",
    label: "セット構成",
    endpoint: "/api/store/courses",
    itemLabel: "セット",
    copy: true,
    deletable: true,
    title: (r) => `${r.name}${active(r)}`,
    sub: (r) =>
      [r.kind || "区分なし", r.duration_minutes ? `${r.duration_minutes}分` : "時間無制限", yen(String(r.price ?? "")), r.no_service_charge ? "サービス料なし" : ""]
        .filter(Boolean)
        .join(" ・ "),
    defaults: { name: "", price: "0", duration_minutes: 60, extension_price: "0", extension_minutes: 60, charge_amount: "0", kind: "", is_active: true, sort_order: 0, extension_options: [], no_service_charge: false },
    fields: [
      { key: "name", label: "名称", type: "text", required: true },
      { key: "kind", label: "区分（入店時のセット構成の入口）", type: "text", hint: "区分が 2 種類以上あると、入店のときに最初に区分を選びます。" },
      { key: "duration_minutes", label: "時間", type: "minutesOrUnlimited" },
      { key: "price", label: "料金（円）", type: "money", required: true },
      {
        key: "charge_amount",
        label: "チャージ料（1人あたり・円）",
        type: "money",
        hint: "0 = チャージなし。入店のときに「チャージ 0円／この額」を選び（最初は 0円）、1 人 1 行の「チャージ」として伝票に入ります。チャージカットはその行の取消で。",
      },
      { key: "extension_options", label: "延長の候補", type: "extOptions", hint: "候補が無いときは、下の「延長（候補なしのとき）」の 1 種類だけになります。" },
      { key: "extension_minutes", label: "延長（候補なしのとき）の分数", type: "int" },
      { key: "extension_price", label: "延長（候補なしのとき）の料金（円）", type: "money" },
      {
        key: "no_service_charge",
        label: "サービス料（TAX）をかけない",
        type: "toggle",
        hint: "オンにすると、このセットで入店した伝票はサービス料をかけずに会計します（消費税はかかります）。商品・指名も含めて伝票全体です。バー料金のセットなどに。変えても、もう入店している伝票は変わりません。",
      },
      { key: "tax_rate", label: "税率（%）", type: "money", omitEmpty: true, placeholder: "空欄 = 今のまま（新しいセットは標準）" },
      { key: "is_active", label: "入店の候補に表示する", type: "toggle" },
      { key: "sort_order", label: "並び順（小さい順）", type: "int" },
      { key: "note", label: "メモ", type: "text" },
    ],
  },
  {
    kind: "master",
    key: "categories",
    label: "カテゴリー",
    endpoint: "/api/store/categories",
    itemLabel: "カテゴリー",
    title: (r) => `${r.name}${active(r)}`,
    sub: (r) => [CATEGORY_KINDS.find((k) => k.value === r.kind)?.label ?? String(r.kind), `並び順 ${r.sort_order}`].join(" ・ "),
    defaults: { name: "", kind: "drink", sort_order: 0, is_active: true },
    fields: [
      { key: "name", label: "カテゴリー名", type: "text", required: true },
      { key: "kind", label: "種別（バックの条件・集計に使う）", type: "select", options: CATEGORY_KINDS },
      { key: "is_active", label: "注文画面に表示する", type: "toggle" },
      { key: "sort_order", label: "並び順（小さい順）", type: "int" },
    ],
  },
  {
    kind: "master",
    key: "products",
    label: "商品",
    endpoint: "/api/store/products",
    itemLabel: "商品",
    title: (r) => `${r.name}${r.short_name ? `（${r.short_name}）` : ""}${active(r)}`,
    sub: (r) => [r.category_name, yen(String(r.price ?? "")), r.is_bottle_keepable ? "キープ可" : "", r.stock_mode && r.stock_mode !== "none" ? "在庫あり" : ""].filter(Boolean).join(" ・ "),
    defaults: { name: "", short_name: "", category: null, price: "0", is_active: true, sort_order: 0, is_bottle_keepable: false },
    fields: [
      { key: "name", label: "商品名（伝票に残る名前）", type: "text", required: true },
      { key: "short_name", label: "略称（注文画面に出す短い名前。空なら商品名）", type: "text" },
      { key: "category", label: "カテゴリー", type: "select", required: true, options: (ctx) => ctx.categories.filter((c) => c.is_active).map((c) => ({ value: String(c.id), label: c.name })) },
      { key: "price", label: "販売価格（円）", type: "money", required: true },
      { key: "is_bottle_keepable", label: "ボトルキープの対象", type: "toggle" },
      { key: "stock_mode", label: "在庫", type: "readonly", format: (r) => `${STOCK_LABEL[String(r.stock_mode ?? "none")] ?? ""}（変更は「商品・在庫・棚卸し」で行います）` },
      { key: "is_active", label: "注文画面に表示する（販売中）", type: "toggle" },
      { key: "sort_order", label: "並び順（小さい順）", type: "int" },
    ],
  },
  {
    kind: "master",
    key: "tags",
    label: "タグ",
    endpoint: "/api/store/tags",
    itemLabel: "タグ",
    title: (r) => `${r.name}${active(r)}`,
    sub: (r) => [r.show_on_floor ? "ホールに表示" : "ホールには出さない", `並び順 ${r.sort_order}`].join(" ・ "),
    swatch: (r) => String(r.color ?? ""),
    defaults: { name: "", color: "", show_on_floor: true, sort_order: 0, is_active: true },
    fields: [
      { key: "name", label: "タグ名", type: "text", required: true },
      { key: "color", label: "色", type: "color" },
      { key: "show_on_floor", label: "ホールの卓カードに表示する", type: "toggle" },
      { key: "is_active", label: "タグ選択の候補に表示する", type: "toggle" },
      { key: "sort_order", label: "並び順（小さい順）", type: "int" },
    ],
  },
];

/** 中央: 一覧・検索・追加 ／ 右: 詳細 */
export function MasterEditor({ section, ctx, onCategoriesChanged, pane }: { section: MasterSection; ctx: Ctx; onCategoriesChanged: () => void; pane: React.CSSProperties }) {
  const { can } = useSession();
  const toast = useToast();
  const canEdit = can("catalog.edit");
  const list = useLoad<Row[]>(section.endpoint);
  const [q, setQ] = useState("");
  const [selected, setSelected] = useState<number | "new" | null>(null);
  const [form, setForm] = useState<Row | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  // 商品ごとのバック（商品だけ）。back = null: まだ読み込めていない（欄を出さず、保存でも触らない）
  const hasBack = section.key === "products" && can("backs.rules.view");
  const canBackEdit = can("backs.rules.edit");
  const backs = useLoad<ProductBacksPayload>(hasBack ? PRODUCT_BACKS_URL : null);
  const backOf = useMemo(() => new Map((backs.data?.backs ?? []).map((b) => [b.product_id, b])), [backs.data]);
  const [back, setBack] = useState<ProductBackDraft | null>(null);
  useEffect(() => {
    if (backs.data && selected !== null) setBack((b) => b ?? backDraftOf(typeof selected === "number" ? backOf.get(selected) : null));
  }, [backs.data, backOf, selected]);

  const rows = useMemo(() => (list.data ?? []).filter((r) => q.trim() === "" || section.title(r).includes(q.trim()) || section.sub(r, ctx).includes(q.trim())), [list.data, q, section, ctx]);

  function pick(r: Row | "new") {
    setError(null);
    if (r === "new") {
      setSelected("new");
      setForm({ ...section.defaults });
    } else {
      setSelected(r.id!);
      setForm({ ...r });
    }
    setBack(backs.data ? backDraftOf(r === "new" ? null : backOf.get(r.id!)) : null);
  }

  async function save() {
    if (!form) return;
    setBusy(true);
    setError(null);
    try {
      const body: Row = {};
      for (const f of section.fields) {
        if (f.type === "readonly") continue;
        let v = form[f.key];
        if (f.omitEmpty && (v === "" || v === null || v === undefined)) continue;
        if (f.type === "int") v = v === "" || v === null || v === undefined ? 0 : Number(v);
        if (f.type === "select" && f.key === "category") v = v ? Number(v) : null;
        if (f.type === "extOptions") v = ((v as { minutes: unknown; price: unknown }[]) ?? []).filter((o) => String(o.minutes) !== "").map((o, i) => ({ minutes: Number(o.minutes), price: String(o.price || "0"), sort_order: i }));
        body[f.key] = v;
      }
      const saved = selected === "new" ? await api<Row>(section.endpoint, { method: "POST", body }) : await api<Row>(`${section.endpoint}/${selected}`, { method: "PATCH", body });
      // 先に選び直す（このあとのバックの保存で失敗しても、もう一度「決定」で同じものを二重に作らない）
      setSelected(saved.id!);
      setForm({ ...saved });
      if (hasBack && canBackEdit && back && backDraftChanged(back, backOf.get(saved.id!))) {
        const d = await saveProductBack(saved.id!, back);
        backs.setData(d);
        setBack(backDraftOf(d.backs.find((b) => b.product_id === saved.id)));
      }
      await list.reload();
      if (section.key === "categories") onCategoriesChanged();
      toast.show({ message: `${section.itemLabel}「${section.title(saved)}」を保存しました` });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function copy() {
    if (typeof selected !== "number") return;
    setBusy(true);
    setError(null);
    try {
      const dup = await api<Row>(`${section.endpoint}/${selected}/copy`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: {} });
      await list.reload();
      setSelected(dup.id!);
      setForm({ ...dup });
      setBack(null);
      toast.show({ message: `「${dup.name}」を作りました。名称や料金を直して「決定」を押してください。` });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  // 削除・非表示は保存済みの状態（一覧の行）で決める（入力中の「入店の候補に表示する」ではなく）
  const savedRow = section.deletable && typeof selected === "number" ? (list.data ?? []).find((r) => r.id === selected) : undefined;

  async function remove() {
    if (!savedRow) return;
    setBusy(true);
    setError(null);
    try {
      await api(`${section.endpoint}/${savedRow.id}`, { method: "DELETE" });
      setConfirmDelete(false);
      setSelected(null);
      setForm(null);
      setBack(null);
      await list.reload();
      toast.show({ message: `${section.itemLabel}「${savedRow.name}」を削除しました` });
    } catch (e) {
      setConfirmDelete(false);
      setError(errorMessage(e));
      // 使われていた（いま使われた）ときは、ボタンを「非表示にする」に変えるため読み直す
      await list.reload();
    } finally {
      setBusy(false);
    }
  }

  async function setVisible(visible: boolean) {
    if (!savedRow) return;
    setBusy(true);
    setError(null);
    try {
      const saved = await api<Row>(`${section.endpoint}/${savedRow.id}`, { method: "PATCH", body: { is_active: visible } });
      // 入力中のほかの項目はそのまま、表示の切り替えだけ反映する
      setForm((x) => ({ ...(x ?? {}), is_active: saved.is_active, in_use: saved.in_use }));
      await list.reload();
      toast.show({ message: visible ? `「${savedRow.name}」を表示に戻しました。入店の候補に出ます。` : `「${savedRow.name}」を非表示にしました。入店の候補に出ません。` });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const missing = form ? section.fields.filter((f) => f.required && (form[f.key] === "" || form[f.key] === null || form[f.key] === undefined)).map((f) => f.label) : [];
  if (hasBack && back && !backDraftReady(back)) missing.push(back.mode === "percent" ? "バックの割合" : "バックの金額");

  return (
    <div className="grid gap-2 min-h-0" style={{ gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1.2fr)" }}>
      <section className="flex flex-col min-h-0" style={pane} aria-label={`${section.label}の一覧`}>
        <h2 className="pos-bar px-3 py-1.5 font-bold text-base rounded-t-[12px] flex justify-between">
          <span>{section.label}</span>
          <span className="num">{list.data?.length ?? 0}件</span>
        </h2>
        <div className="p-1.5 flex gap-1.5">
          <input className="input" style={{ minHeight: 46 }} value={q} onChange={(e) => setQ(e.target.value)} placeholder="検索" aria-label={`${section.label}を検索`} />
          {canEdit && (
            <button className="btn btn-plus whitespace-nowrap" style={{ minHeight: 46 }} onClick={() => pick("new")}>
              ＋ 追加
            </button>
          )}
        </div>
        <div className="flex-1 overflow-y-auto p-1.5 pt-0 space-y-1.5">
          <ErrorBox error={list.error} onRetry={() => list.reload(false)} />
          {list.loading && <Spinner />}
          {!list.loading && rows.length === 0 && <Empty>{q ? "見つかりません。" : `${section.label}がまだありません。`}</Empty>}
          {rows.map((r) => {
            const on = selected === r.id;
            return (
              <button key={r.id} className={`w-full rounded-xl px-2 py-1 text-left flex items-center gap-2 ${on ? "pos-selected" : ""}`} style={{ minHeight: 52, ...(on ? {} : { background: "var(--color-panel2)", border: "1px solid var(--color-border)", opacity: r.is_active === false ? 0.6 : 1 }) }} onClick={() => pick(r)} aria-pressed={on}>
                {section.swatch && <span className="inline-block rounded-full shrink-0" style={{ width: 18, height: 18, background: section.swatch(r) || "transparent", border: "1px solid rgba(128,128,128,0.6)" }} aria-hidden />}
                <span className="min-w-0">
                  <span className="block font-bold leading-tight truncate">{section.title(r)}</span>
                  <span className="block text-xs truncate" style={{ opacity: 0.8 }}>
                    {section.sub(r, ctx)}
                    {hasBack && productBackLabel(backOf.get(r.id!)) && ` ・ ${productBackLabel(backOf.get(r.id!))}`}
                  </span>
                </span>
              </button>
            );
          })}
        </div>
      </section>

      <section className="flex flex-col min-h-0" style={pane} aria-label="詳細">
        <h2 className="pos-bar px-3 py-1.5 font-bold text-base rounded-t-[12px]">{form ? (selected === "new" ? `${section.itemLabel}を追加` : `${section.itemLabel}の詳細`) : "詳細"}</h2>
        {!form ? (
          <Empty>左の一覧から選ぶか、「＋ 追加」を押してください。</Empty>
        ) : (
          <>
            <div className="flex-1 overflow-y-auto p-2 space-y-2">
              {!canEdit && <p className="badge badge-warn">見るだけです（変更には商品・卓の編集権限が必要です）</p>}
              {section.fields.map((f) => (
                <Fragment key={f.key}>
                  <FieldInput spec={f} value={form[f.key]} row={form} ctx={ctx} disabled={!canEdit || busy} onChange={(v) => setForm((x) => ({ ...(x ?? {}), [f.key]: v }))} />
                  {/* 商品: 販売価格のすぐ下に、キャストへのバック */}
                  {hasBack && back && f.key === "price" && (
                    <ProductBackField draft={back} onChange={setBack} row={typeof selected === "number" ? backOf.get(selected) : null} canEdit={canBackEdit} disabled={!canEdit || busy} large />
                  )}
                </Fragment>
              ))}
              <ErrorBox error={backs.error} onRetry={() => backs.reload(false)} />
            </div>
            <div className="p-2 border-t space-y-1" style={{ borderColor: "var(--color-border)" }}>
              {error && (
                <p className="font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
                  {error}
                </p>
              )}
              {canEdit && savedRow?.in_use === true && (
                <p className="text-xs" style={{ color: "var(--color-muted)" }}>
                  過去の伝票で使っているので削除できません。{savedRow.is_active === false ? "非表示のため、入店の候補に出ていません。" : "「非表示にする」で入店の候補から外せます。"}
                </p>
              )}
              {canEdit && (
                <div className="flex gap-2">
                  {savedRow &&
                    (savedRow.in_use === true ? (
                      <button className="btn whitespace-nowrap" onClick={() => setVisible(savedRow.is_active === false)} disabled={busy}>
                        {savedRow.is_active === false ? "表示に戻す" : "非表示にする"}
                      </button>
                    ) : (
                      <button className="btn btn-danger whitespace-nowrap" onClick={() => setConfirmDelete(true)} disabled={busy}>
                        削除
                      </button>
                    ))}
                  {section.copy && typeof selected === "number" && (
                    <button className="btn" onClick={copy} disabled={busy}>
                      コピー
                    </button>
                  )}
                  <button className="btn btn-lg btn-primary flex-1" onClick={save} disabled={busy || missing.length > 0}>
                    {busy ? "保存中…" : missing.length ? `${missing[0]} を入れてください` : "決定"}
                  </button>
                </div>
              )}
            </div>
          </>
        )}
      </section>
      {confirmDelete && savedRow && (
        <ConfirmDialog
          title={`${section.itemLabel}を削除`}
          message={`「${savedRow.name}」を削除します。延長の候補も一緒に消え、元に戻せません。`}
          confirmLabel="削除する"
          danger
          busy={busy}
          onConfirm={remove}
          onCancel={() => setConfirmDelete(false)}
        />
      )}
    </div>
  );
}

export function FieldInput({ spec, value, row, ctx, disabled, onChange }: { spec: FieldSpec; value: unknown; row: Row; ctx: Ctx; disabled: boolean; onChange: (v: unknown) => void }) {
  const label = (
    <span className="label" style={{ fontSize: "0.9rem" }}>
      {spec.label}
      {spec.required && <span style={{ color: "var(--color-danger)" }}> *</span>}
    </span>
  );
  const hint = spec.hint && (
    <span className="block text-xs mt-0.5" style={{ color: "var(--color-muted)" }}>
      {spec.hint}
    </span>
  );
  const digits = (s: string) => s.replace(/[^\d.]/g, "");
  if (spec.type === "readonly") {
    return (
      <div>
        {label}
        <div className="card-2" style={{ padding: "0.5rem 0.7rem" }}>
          {spec.format ? spec.format(row) : String(value ?? "")}
        </div>
      </div>
    );
  }
  if (spec.type === "toggle") {
    const on = !!value;
    const button = (
      <button type="button" role="switch" aria-checked={on} aria-label={spec.label} disabled={disabled} onClick={() => onChange(!on)} className="flex items-center gap-3 px-3 rounded-xl w-full text-left" style={{ minHeight: 52, background: "var(--color-panel2)", border: "1px solid var(--color-border)" }}>
        <span className="relative inline-block h-7 w-12 rounded-full shrink-0" style={{ background: on ? "var(--color-ok)" : "var(--color-panel3)", border: "1px solid var(--color-border)" }}>
          <span className="absolute top-1 h-5 w-5 rounded-full bg-white" style={{ left: on ? 26 : 4, boxShadow: "0 1px 2px rgba(0,0,0,0.4)" }} />
        </span>
        <span>
          {spec.label} <span className="text-sm font-bold">（{on ? "はい" : "いいえ"}）</span>
        </span>
      </button>
    );
    return hint ? (
      <div>
        {button}
        {hint}
      </div>
    ) : (
      button
    );
  }
  if (spec.type === "color") {
    return (
      <div>
        {label}
        <div className="flex flex-wrap gap-2" role="group" aria-label={spec.label}>
          {COLORS.map((c) => (
            <button key={c || "none"} type="button" disabled={disabled} onClick={() => onChange(c)} aria-pressed={(value ?? "") === c} aria-label={c ? `色 ${c}` : "色なし"} className="rounded-full flex items-center justify-center text-xs" style={{ width: 44, height: 44, background: c || "var(--color-panel2)", border: (value ?? "") === c ? "4px solid var(--color-text)" : "2px solid rgba(0,0,0,0.25)" }}>
              {c ? "" : "なし"}
            </button>
          ))}
        </div>
      </div>
    );
  }
  if (spec.type === "segment") {
    const options = typeof spec.options === "function" ? spec.options(ctx) : spec.options ?? [];
    const current = value === null || value === undefined ? "" : String(value);
    return (
      <div>
        {label}
        <div className="flex flex-wrap gap-2" role="radiogroup" aria-label={spec.label} data-testid={spec.testId}>
          {options.map((o) => (
            <button key={o.value} type="button" role="radio" aria-checked={current === o.value} disabled={disabled} onClick={() => onChange(spec.numeric ? Number(o.value) : o.value)} className={`btn ${current === o.value ? "btn-primary" : ""}`} style={{ minHeight: 52 }}>
              {o.label}
            </button>
          ))}
        </div>
        {hint}
      </div>
    );
  }
  if (spec.type === "time") {
    return (
      <label className="block">
        {label}
        <input type="time" className="input" style={{ maxWidth: 200 }} value={String(value ?? "").slice(0, 5)} disabled={disabled} onChange={(e) => onChange(e.target.value)} aria-label={spec.label} data-testid={spec.testId} />
        {hint}
      </label>
    );
  }
  if (spec.type === "textarea") {
    return (
      <label className="block">
        {label}
        <textarea className="input" rows={3} value={String(value ?? "")} disabled={disabled} onChange={(e) => onChange(e.target.value)} aria-label={spec.label} data-testid={spec.testId} />
        {hint}
      </label>
    );
  }
  if (spec.type === "select") {
    const options = typeof spec.options === "function" ? spec.options(ctx) : spec.options ?? [];
    return (
      <label className="block">
        {label}
        <select className="input" value={value === null || value === undefined ? "" : String(value)} disabled={disabled} onChange={(e) => onChange(spec.numeric ? Number(e.target.value) : e.target.value)} data-testid={spec.testId}>
          {spec.key === "category" && <option value="">選んでください</option>}
          {options.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
        {hint}
      </label>
    );
  }
  if (spec.type === "minutesOrUnlimited") {
    const unlimited = value === null || value === undefined || value === "";
    return (
      <div>
        {label}
        <div className="flex items-center gap-2">
          <button type="button" className={`btn ${unlimited ? "btn-primary" : ""}`} disabled={disabled} onClick={() => onChange(unlimited ? 60 : null)} aria-pressed={unlimited}>
            時間無制限
          </button>
          {!unlimited && (
            <>
              <input className="input num" style={{ maxWidth: 130 }} inputMode="numeric" value={String(value)} disabled={disabled} onChange={(e) => onChange(e.target.value.replace(/[^\d]/g, "") === "" ? "" : Number(e.target.value.replace(/[^\d]/g, "")))} aria-label="時間（分）" />
              <span>分</span>
            </>
          )}
        </div>
      </div>
    );
  }
  if (spec.type === "extOptions") {
    const list = (value as { minutes: number | string; price: string }[]) ?? [];
    const set = (i: number, patch: Partial<{ minutes: number | string; price: string }>) => onChange(list.map((o, j) => (j === i ? { ...o, ...patch } : o)));
    return (
      <div role="group" aria-label={spec.label}>
        {label}
        <div className="space-y-1.5">
          {list.map((o, i) => (
            <div key={i} className="flex items-center gap-2">
              <input className="input num" style={{ maxWidth: 110 }} inputMode="numeric" value={String(o.minutes ?? "")} disabled={disabled} onChange={(e) => set(i, { minutes: e.target.value.replace(/[^\d]/g, "") })} aria-label={`延長 ${i + 1} の分数`} />
              <span>分</span>
              <input className="input num" style={{ maxWidth: 150 }} inputMode="numeric" value={String(o.price ?? "").replace(/\.00$/, "")} disabled={disabled} onChange={(e) => set(i, { price: e.target.value.replace(/[^\d]/g, "") })} aria-label={`延長 ${i + 1} の料金`} />
              <span>円</span>
              <button type="button" className="btn btn-minus" style={{ minHeight: 46, minWidth: 46, padding: 0 }} disabled={disabled} onClick={() => onChange(list.filter((_, j) => j !== i))} aria-label={`延長 ${i + 1} を消す`}>
                −
              </button>
            </div>
          ))}
          <button type="button" className="btn btn-sm" disabled={disabled} onClick={() => onChange([...list, { minutes: "", price: "" }])}>
            ＋ 延長の候補を足す
          </button>
        </div>
        {hint}
      </div>
    );
  }
  const numeric = spec.type !== "text";
  const shown = value === null || value === undefined ? "" : spec.type === "money" || spec.type === "moneyOrNull" ? String(value).replace(/\.00$/, "") : String(value);
  return (
    <label className="block">
      {label}
      <input
        className={`input ${numeric ? "num" : ""}`}
        inputMode={numeric ? "decimal" : undefined}
        value={shown}
        disabled={disabled}
        placeholder={spec.placeholder ?? (spec.type === "moneyOrNull" ? "未設定" : undefined)}
        onChange={(e) => onChange(spec.type === "text" ? e.target.value : spec.type === "int" ? e.target.value.replace(/[^\d]/g, "") : digits(e.target.value))}
        onFocus={(e) => e.currentTarget.scrollIntoView({ block: "center", behavior: "smooth" })}
        aria-label={spec.label}
        data-testid={spec.testId}
      />
      {hint}
    </label>
  );
}