"use client";

import { useState } from "react";
import { Empty, ErrorBox, Field, Modal, Spinner, Toggle, type SaveState } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate, yen } from "@/lib/format";
import { useTx } from "@/lib/terms";
import type { Category, Employee, Product } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";

/** バック設定（詳しく）: 店舗共通・個人別のバックルールの一覧と編集。見るのは backs.rules.view、変えるのは backs.rules.edit */

type BackRule = {
  id: number;
  employee: number | null;
  employee_name: string | null;
  name: string;
  target_type: string;
  category_kind: string;
  category: number | null;
  category_name: string | null;
  product: number | null;
  product_name: string | null;
  calc_type: "fixed" | "percent";
  value: string;
  basis: string;
  include_discount: boolean;
  include_service_charge: boolean;
  rounding: string;
  /** 対象が「指名伝票の小計」「同伴伝票の小計」のときだけ使う */
  subtotal_basis: "subtotal" | "set_extension" | "total";
  split_mode: "equal" | "half_each" | "full_each";
  confirm_timing: string;
  effective_from: string;
  effective_to: string | null;
  is_active: boolean;
  note: string;
};

const TARGET_LABELS: Record<string, string> = {
  all_products: "全商品", category_kind: "カテゴリ種別", category: "カテゴリ", product: "商品",
  yobi: "呼び（1 回ごと）", douhan: "同伴（1 回ごと）", nomination: "本指名（1 回ごと）", jounai: "場内指名（1 回ごと）",
  yobi_subtotal: "呼びのある会計（会計の%）", douhan_subtotal: "同伴のある会計（会計の%）",
  nomination_subtotal: "本指名のある会計（会計の%）", jounai_subtotal: "場内指名のある会計（会計の%）",
  seat_move: "席移動（1 回ごと）", catch: "キャッチ（1 回ごと）",
  seat_move_subtotal: "席移動のある会計（会計の%）", catch_subtotal: "キャッチのある会計（会計の%）",
};
const SUBTOTAL_TARGETS = ["yobi_subtotal", "douhan_subtotal", "nomination_subtotal", "jounai_subtotal", "seat_move_subtotal", "catch_subtotal"];
const SUBTOTAL_BASIS_LABELS: Record<string, string> = {
  set_extension: "セット料金＋延長だけ",
  subtotal: "会計全体（TAX・サービス料の前）",
  total: "会計全体（TAX・サービス料込みの請求額）",
};
const SPLIT_LABELS: Record<string, string> = { equal: "人数で均等に割る", half_each: "それぞれに半分（2 人以上）", full_each: "それぞれに全額" };
const KIND_LABELS: Record<string, string> = { drink: "ドリンク", cast_drink: "キャストドリンク", bottle: "ボトル", shot: "ショット", food: "フード", other: "その他" };

export function BacksTab({ canEdit, setSave }: { canEdit: boolean; setSave: (s: SaveState) => void }) {
  const tx = useTx();
  const rules = useLoad<BackRule[]>("/api/staff/back-rules");
  const employees = useLoad<Employee[]>("/api/staff/employees?active=1");
  const categories = useLoad<Category[]>("/api/store/categories");
  const products = useLoad<Product[]>("/api/store/products");
  const [editing, setEditing] = useState<BackRule | "new" | null>(null);
  const empty: Omit<BackRule, "id" | "employee_name" | "category_name" | "product_name"> = {
    employee: null, name: "", target_type: "category_kind", category_kind: "cast_drink", category: null, product: null, calc_type: "percent", value: "50", basis: "tax_included",
    include_discount: true, include_service_charge: false, rounding: "floor", subtotal_basis: "subtotal", split_mode: "equal", confirm_timing: "checkout", effective_from: new Date().toISOString().slice(0, 10), effective_to: null, is_active: true, note: "",
  };
  const [form, setForm] = useState(empty);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  function open(r: BackRule | "new") {
    setEditing(r);
    setForm(r === "new" ? empty : { ...r });
  }
  const common = (rules.data ?? []).filter((r) => r.employee === null);
  const personal = (rules.data ?? []).filter((r) => r.employee !== null);
  const Row = ({ r }: { r: BackRule }) => (
    <tr style={{ opacity: r.is_active ? 1 : 0.5 }}>
      <td className="font-semibold">
        {r.employee_name && <span className="badge mr-1">{r.employee_name}</span>}
        {r.name}
      </td>
      <td>
        {tx(TARGET_LABELS[r.target_type] ?? r.target_type)}
        {r.target_type === "category_kind" && `: ${KIND_LABELS[r.category_kind] ?? r.category_kind}`}
        {r.target_type === "category" && `: ${r.category_name}`}
        {r.target_type === "product" && `: ${r.product_name}`}
      </td>
      <td className="num">
        {r.calc_type === "percent"
          ? SUBTOTAL_TARGETS.includes(r.target_type)
            ? `${Number(r.value)}%（${SUBTOTAL_BASIS_LABELS[r.subtotal_basis] ?? r.subtotal_basis}）`
            : `${Number(r.value)}%（${r.basis === "tax_excluded" ? "税抜" : "税込"}基準）`
          : yen(r.value)}
      </td>
      <td className="text-sm">
        {r.include_discount ? "値引き反映" : "値引き無視"} /{" "}
        {SUBTOTAL_TARGETS.includes(r.target_type) ? `複数人は${SPLIT_LABELS[r.split_mode] ?? r.split_mode}` : r.include_service_charge ? "サ料含む" : "サ料除く"} / {{ floor: "切捨", ceil: "切上", half_up: "四捨五入" }[r.rounding]} / {{ order: "注文時", checkout: "会計時", payment: "入金時" }[r.confirm_timing]}
      </td>
      <td className="num">
        {fmtDate(r.effective_from)}
        {r.effective_to && ` 〜 ${fmtDate(r.effective_to)}`}
      </td>
      <td>
        {canEdit && (
          <button className="btn btn-sm" onClick={() => open(r)}>
            編集
          </button>
        )}
      </td>
    </tr>
  );
  return (
    <div className="space-y-4">
      <ErrorBox error={rules.error || err} />
      <div className="card-2 text-sm">
        優先順位: <strong>個人別 ＞ 店舗共通</strong>。対象の具体性: 商品 ＞ カテゴリ ＞ カテゴリ種別 ＞ 全商品。同じ条件なら適用開始日が新しいものを使います。計算条件は発生時点のスナップショットとして保存され、設定変更後も確定済みのバックは変わりません。
      </div>
      {canEdit && (
        <button className="btn btn-primary" onClick={() => open("new")}>
          ＋ バック設定を追加
        </button>
      )}
      {rules.loading && <Spinner />}
      {[
        { title: "店舗共通ルール", rows: common },
        { title: "個人別ルール", rows: personal },
      ].map((g) => (
        <div key={g.title} className="card scroll-x">
          <h2 className="font-bold mb-2">{g.title}</h2>
          {g.rows.length === 0 && <Empty>設定がありません</Empty>}
          {g.rows.length > 0 && (
            <table className="table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>対象</th>
                  <th>計算</th>
                  <th>条件</th>
                  <th>適用期間</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {g.rows.map((r) => (
                  <Row key={r.id} r={r} />
                ))}
              </tbody>
            </table>
          )}
        </div>
      ))}
      {editing && (
        <Modal
          title={editing === "new" ? "バック設定を追加" : `${editing.name} を編集`}
          wide
          onClose={() => setEditing(null)}
          footer={
            <>
              <button className="btn" onClick={() => setEditing(null)}>
                キャンセル
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !form.name || form.value === ""}
                onClick={async () => {
                  setBusy(true);
                  setSave({ kind: "saving" });
                  try {
                    const body = { ...form, category: form.target_type === "category" ? form.category : null, product: form.target_type === "product" ? form.product : null, category_kind: form.target_type === "category_kind" ? form.category_kind : "" };
                    if (editing === "new") await api("/api/staff/back-rules", { method: "POST", body });
                    else await api(`/api/staff/back-rules/${editing.id}`, { method: "PATCH", body });
                    setSave({ kind: "saved" });
                    setEditing(null);
                    await rules.reload();
                  } catch (e) {
                    setErr(e);
                    setSave({ kind: "error", error: e });
                  } finally {
                    setBusy(false);
                  }
                }}
              >
                保存
              </button>
            </>
          }
        >
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            <Field label="名称">
              <input className="input" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
            </Field>
            <Field label="適用する従業員（空欄＝店舗共通）">
              <select className="input" value={form.employee ?? ""} onChange={(e) => setForm({ ...form, employee: e.target.value ? Number(e.target.value) : null })}>
                <option value="">店舗共通</option>
                {employees.data?.map((emp) => (
                  <option key={emp.id} value={emp.id}>
                    {emp.display_name}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="対象">
              <select className="input" value={form.target_type} onChange={(e) => setForm({ ...form, target_type: e.target.value })}>
                {Object.entries(TARGET_LABELS).map(([k, v]) => (
                  <option key={k} value={k}>
                    {tx(v)}
                  </option>
                ))}
              </select>
            </Field>
            {form.target_type === "category_kind" && (
              <Field label="カテゴリ種別">
                <select className="input" value={form.category_kind} onChange={(e) => setForm({ ...form, category_kind: e.target.value })}>
                  {Object.entries(KIND_LABELS).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
                </select>
              </Field>
            )}
            {form.target_type === "category" && (
              <Field label="カテゴリ">
                <select className="input" value={form.category ?? ""} onChange={(e) => setForm({ ...form, category: e.target.value ? Number(e.target.value) : null })}>
                  <option value="">選択</option>
                  {categories.data?.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                    </option>
                  ))}
                </select>
              </Field>
            )}
            {form.target_type === "product" && (
              <Field label="商品">
                <select className="input" value={form.product ?? ""} onChange={(e) => setForm({ ...form, product: e.target.value ? Number(e.target.value) : null })}>
                  <option value="">選択</option>
                  {products.data?.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                    </option>
                  ))}
                </select>
              </Field>
            )}
            <Field label="計算方法">
              <select className="input" value={form.calc_type} onChange={(e) => setForm({ ...form, calc_type: e.target.value as "fixed" | "percent" })}>
                <option value="percent">割合（%）</option>
                <option value="fixed">固定額（円・数量ごと）</option>
              </select>
            </Field>
            <Field label={form.calc_type === "percent" ? "割合（%）" : "固定額（円）"}>
              <input className="input" inputMode="decimal" value={form.value} onChange={(e) => setForm({ ...form, value: e.target.value })} />
            </Field>
            {SUBTOTAL_TARGETS.includes(form.target_type) ? (
              <>
                <Field label="バックの基準にする金額" hint="会計を確定したときの金額で計算します。">
                  <select className="input" value={form.subtotal_basis} onChange={(e) => setForm({ ...form, subtotal_basis: e.target.value as BackRule["subtotal_basis"] })} aria-label="バックの基準にする金額">
                    {Object.entries(SUBTOTAL_BASIS_LABELS).map(([k, v]) => (
                      <option key={k} value={k}>
                        {v}
                      </option>
                    ))}
                  </select>
                </Field>
                <Field label="1 つの会計で対象のキャストが複数のとき">
                  <select className="input" value={form.split_mode} onChange={(e) => setForm({ ...form, split_mode: e.target.value as BackRule["split_mode"] })} aria-label="複数人のときの分け方">
                    {Object.entries(SPLIT_LABELS).map(([k, v]) => (
                      <option key={k} value={k}>
                        {v}
                      </option>
                    ))}
                  </select>
                </Field>
                <Toggle
                  checked={form.include_discount}
                  onChange={(v) => setForm({ ...form, include_discount: v })}
                  label={form.subtotal_basis === "total" ? "値引きを反映（請求額は常に値引き後）" : "値引きを反映（セット＋延長だけのときは割合で按分）"}
                />
              </>
            ) : (
              <>
                <Field label="計算基準">
                  <select className="input" value={form.basis} onChange={(e) => setForm({ ...form, basis: e.target.value })}>
                    <option value="tax_included">税込金額</option>
                    <option value="tax_excluded">税抜金額</option>
                  </select>
                </Field>
                <Toggle checked={form.include_discount} onChange={(v) => setForm({ ...form, include_discount: v })} label="値引きを反映（伝票の値引き割合を按分）" />
                <Toggle checked={form.include_service_charge} onChange={(v) => setForm({ ...form, include_service_charge: v })} label="サービス料を含める" />
              </>
            )}
            <Field label="端数処理">
              <select className="input" value={form.rounding} onChange={(e) => setForm({ ...form, rounding: e.target.value })}>
                <option value="floor">切り捨て</option>
                <option value="ceil">切り上げ</option>
                <option value="half_up">四捨五入</option>
              </select>
            </Field>
            <Field label="確定する時点">
              <select className="input" value={form.confirm_timing} onChange={(e) => setForm({ ...form, confirm_timing: e.target.value })}>
                <option value="order">注文時</option>
                <option value="checkout">会計確定時</option>
                <option value="payment">入金完了時</option>
              </select>
            </Field>
            <Field label="適用開始日">
              <input type="date" className="input" value={form.effective_from} onChange={(e) => setForm({ ...form, effective_from: e.target.value })} />
            </Field>
            <Field label="適用終了日（任意）">
              <input type="date" className="input" value={form.effective_to ?? ""} onChange={(e) => setForm({ ...form, effective_to: e.target.value || null })} />
            </Field>
            <Toggle checked={form.is_active} onChange={(v) => setForm({ ...form, is_active: v })} label="有効" />
            <div className="md:col-span-3">
              <Field label="メモ">
                <input className="input" value={form.note} onChange={(e) => setForm({ ...form, note: e.target.value })} />
              </Field>
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}