"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useToast } from "@/components/Toast";
import { ErrorBox, Field, Spinner, Toggle } from "@/components/ui";
import { api, errorMessage } from "@/lib/api";
import { yen } from "@/lib/format";
import { useSession } from "@/lib/session";
import type { Course, PayoutDeductionItem, StoreSettings } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";
import { FieldInput, type FieldSpec, type Option, type Row } from "./MasterEditor";

/**
 * 店舗設定（1 画面）の右側に出す、店舗設定（/api/store/settings）の入力欄。
 * 項目ごとに「決定」で、その項目のぶんだけを保存する（ほかの項目で入れかけた値は送らない）。
 * 読むのは settings.view、変えるのは settings.edit。金額の計算はここではしない（設定の値を送るだけ）。
 */

export const PANE = { background: "var(--color-panel)", border: "1.5px solid var(--color-border)", borderRadius: 14 } as const;

/** 右側の枠: 金の見出し ＋ 中身（縦にスクロール）＋ 下の「決定」 */
export function SettingsPane({ title, children, footer }: { title: string; children: React.ReactNode; footer?: React.ReactNode }) {
  return (
    <section className="flex flex-col min-h-0" style={PANE} aria-label={title}>
      <h2 className="pos-bar px-3 py-1.5 font-bold text-base rounded-t-[12px]">{title}</h2>
      <div className="flex-1 overflow-y-auto p-3">
        <div className="space-y-4" style={{ maxWidth: 1040 }}>
          {children}
        </div>
      </div>
      {footer && (
        <div className="p-2 border-t flex items-center gap-3" style={{ borderColor: "var(--color-border)" }}>
          {footer}
        </div>
      )}
    </section>
  );
}

/** 見出しのない枠（プリンター・カード端末・権限など、部品が自分で保存するもの） */
export function ScrollPane({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="min-h-0 overflow-y-auto p-2 space-y-3" style={PANE} role="region" aria-label={label}>
      {children}
    </div>
  );
}

type Keys = readonly (keyof StoreSettings)[];

function pick(d: StoreSettings, keys: Keys): Row {
  return Object.fromEntries(keys.map((k) => [k, d[k]]));
}

/** 店舗設定のうち keys の項目だけを編集して保存する。onDirty: 保存していない変更があるか（項目を移るときの確認に使う） */
export function useStoreSettingsForm(keys: Keys, label: string, onDirty?: (dirty: boolean) => void) {
  const { can } = useSession();
  const toast = useToast();
  const canEdit = can("settings.edit");
  // 入力の途中で別のアプリから戻っても、読み直して入力を消さない
  const st = useLoad<StoreSettings>("/api/store/settings", [], { refetchOnFocus: false });
  const [form, setForm] = useState<Row | null>(null);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const keyList = keys.join(",");
  useEffect(() => {
    if (st.data) setForm(pick(st.data, keys));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [st.data, keyList]);
  useEffect(() => () => onDirty?.(false), []); // eslint-disable-line react-hooks/exhaustive-deps

  function mark(v: boolean) {
    setDirty(v);
    onDirty?.(v);
  }
  function set(patch: Row) {
    setForm((x) => ({ ...(x ?? {}), ...patch }));
    mark(true);
  }
  /** body を渡さなければ、いまの入力をそのまま送る */
  async function save(body?: Row) {
    if (!form) return;
    setBusy(true);
    setError(null);
    try {
      const d = await api<StoreSettings>("/api/store/settings", { method: "PUT", body: body ?? form });
      st.setData(d);
      setForm(pick(d, keys));
      mark(false);
      toast.show({ message: `${label} を保存しました` });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }
  return { st, form, set, save, busy, error, dirty, canEdit, data: st.data };
}

/** 「決定」の行（保存していない変更があるときだけ押せる） */
function SaveFooter({ busy, dirty, error, canEdit, onSave }: { busy: boolean; dirty: boolean; error: string | null; canEdit: boolean; onSave: () => void }) {
  return (
    <>
      <span className="text-sm flex-1" style={{ color: error ? "var(--color-danger)" : "var(--color-muted)" }} role={error ? "alert" : undefined}>
        {error ?? (dirty ? "まだ保存していません。「決定」で保存します。" : "")}
      </span>
      {canEdit && (
        <button className="btn btn-lg btn-primary" style={{ minWidth: 220 }} onClick={onSave} disabled={busy || !dirty}>
          {busy ? "保存中…" : "決定"}
        </button>
      )}
    </>
  );
}

export type FormBlock = { title?: string; intro?: string; fields: FieldSpec[]; example?: (row: Row) => string | null };
export type FormDef = { label: string; intro: string; blocks: FormBlock[] };

/** 入力欄を並べただけの設定（営業日・卓の時間・料金計算・時給の計算） */
export function SettingsFormPane({ def, onDirty, after }: { def: FormDef; onDirty?: (dirty: boolean) => void; after?: React.ReactNode }) {
  const fields = def.blocks.flatMap((b) => b.fields);
  const keys = fields.map((f) => f.key as keyof StoreSettings);
  const { st, form, set, save, busy, error, dirty, canEdit } = useStoreSettingsForm(keys, def.label, onDirty);

  function submit() {
    if (!form) return;
    const body: Row = {};
    for (const f of fields) {
      let v = form[f.key];
      if (f.type === "moneyOrNull") v = v === "" || v === null || v === undefined ? null : String(v);
      if (f.type === "int") v = Number(v || 0);
      if (f.numeric) v = Number(v);
      body[f.key] = v;
    }
    save(body);
  }

  return (
    <SettingsPane title={def.label} footer={<SaveFooter busy={busy} dirty={dirty} error={error} canEdit={canEdit} onSave={submit} />}>
      <p style={{ color: "var(--color-muted)" }}>{def.intro}</p>
      <ErrorBox error={st.error} onRetry={() => st.reload(false)} />
      {st.loading && <Spinner />}
      {!canEdit && <p className="badge badge-warn">見るだけです（変更には店舗設定の編集権限が必要です）</p>}
      {form &&
        def.blocks.map((b, i) => {
          const example = b.example?.(form);
          return (
            <div key={b.title ?? i} className="card-2 space-y-3" role="group" aria-label={b.title ?? def.label}>
              {b.title && <h3 className="font-bold text-lg">{b.title}</h3>}
              {b.intro && (
                <p className="text-sm" style={{ color: "var(--color-muted)" }}>
                  {b.intro}
                </p>
              )}
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                {b.fields
                  .filter((f) => !f.showIf || f.showIf(form))
                  .map((f) => (
                    <div key={f.key} className={f.wide || f.type === "segment" || f.type === "textarea" ? "lg:col-span-2" : undefined}>
                      <FieldInput spec={f} value={form[f.key]} row={form} ctx={{ categories: [] }} disabled={!canEdit || busy} onChange={(v) => set({ [f.key]: v })} />
                    </div>
                  ))}
              </div>
              {example && (
                <p className="rounded-xl px-3 py-2 font-semibold" style={{ background: "var(--color-panel)", border: "1px dashed var(--color-border)" }} data-testid={`example-${i}`}>
                  {example}
                </p>
              )}
            </div>
          );
        })}
      {after}
    </SettingsPane>
  );
}

// ---- 項目の定義 ---------------------------------------------------------------

const ROUND: Option[] = [
  { value: "floor", label: "切り捨て" },
  { value: "ceil", label: "切り上げ" },
  { value: "half_up", label: "四捨五入" },
];
// 端数を何円単位で処理するか（サーバーが受け付けるのは 1 / 10 / 100 / 1000）
const ROUND_UNIT: Option[] = [
  { value: "1", label: "1円単位（1円未満の端数）" },
  { value: "10", label: "10円単位" },
  { value: "100", label: "100円単位" },
  { value: "1000", label: "1000円単位" },
];
const ALARM: Option[] = [
  { value: "10", label: "10 分前のみ" },
  { value: "5", label: "5 分前のみ" },
  { value: "both", label: "10 分前と 5 分前の両方" },
];

/** 例の表示用: 分（0 時からの分）を unit 分単位にそろえる。サーバーの align_to_unit と同じ決まり */
function alignMinutes(minutes: number, unit: number, mode: string): number {
  if (unit <= 1) return minutes;
  const over = minutes % unit;
  if (over === 0) return minutes;
  return mode === "ceil" ? minutes - over + unit : minutes - over;
}
function hhmm(minutes: number): string {
  const m = ((minutes % 1440) + 1440) % 1440;
  return `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}`;
}
function span(minutes: number): string {
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return h && m ? `${h}時間${m}分` : h ? `${h}時間` : `${m}分`;
}

export const HOURS_FORM: FormDef = {
  label: "営業日・レジ",
  intro: "1 日の区切りと、レジを開けるときの決まりです。",
  blocks: [
    {
      fields: [
        { key: "business_day_switch_time", label: "営業日の切替時刻", type: "time", hint: "この時刻より前は前日の営業分として集計します（深夜 0 時をまたいでも同じ営業日）。" },
        { key: "default_opening_float", label: "既定の釣銭準備金（円）", type: "money" },
        { key: "receivable_allowed", label: "ツケ・未収を許可する", type: "toggle" },
        { key: "settings_note", label: "設定メモ（仮設定の明示など）", type: "textarea" },
      ],
    },
  ],
};

export const TABLE_TIME_FORM: FormDef = {
  label: "卓の時間・アラート",
  intro: "セットの時間の数え方と、終了が近づいたときのお知らせです。変えたあとの入店・合流から使われ、もう入店している卓の時間は変わりません。",
  blocks: [
    {
      title: "途中で合流した人の時間",
      fields: [
        {
          key: "join_time_mode",
          label: "あとから同じ卓に入った人の終了時刻",
          type: "segment",
          options: [
            { value: "table", label: "卓の時間に合わせる" },
            { value: "own", label: "合流した人ごとに数える" },
          ],
          hint: "「卓の時間に合わせる」: 最初に入った人の開始・終了が卓の時間になり、あとから入った人も同じ終了時刻になります（セット料金は 1 人分そのまま。延長した卓に入った人は、延長後の終了時刻になります）。時間無制限の卓・時間無制限で入る人は合わせません。",
        },
      ],
      example: (r) =>
        r.join_time_mode === "own"
          ? "例: 22:32 に入店（60分）した卓に 23:00 に合流 → 最初の人は 23:32 まで、合流した人は 0:00 まで。"
          : "例: 22:32 に入店（60分）した卓に 23:00 に合流 → 2 人とも 23:32 まで。",
    },
    {
      title: "セットの開始時刻の単位",
      fields: [
        {
          key: "set_time_unit",
          label: "開始時刻をそろえる単位",
          type: "segment",
          numeric: true,
          options: [
            { value: "1", label: "1分（入店した時刻のまま）" },
            { value: "5", label: "5分" },
            { value: "10", label: "10分" },
            { value: "15", label: "15分" },
          ],
        },
        {
          key: "set_time_rounding",
          label: "そろえ方",
          type: "segment",
          showIf: (r) => Number(r.set_time_unit) > 1,
          options: [
            { value: "ceil", label: "切り上げ（次の区切りから）" },
            { value: "floor", label: "切り捨て（前の区切りから）" },
          ],
        },
      ],
      example: (r) => {
        const unit = Number(r.set_time_unit) || 1;
        const start = alignMinutes(22 * 60 + 32, unit, String(r.set_time_rounding));
        return `例: 22:32 に入店（60分）→ ${hhmm(start)} 開始・${hhmm(start + 60)} 終了。`;
      },
    },
    {
      title: "会計アラート",
      intro: "セットの終了が近づいたときのお知らせ（画面上部の帯と卓カードの色）を、いつ出すかを選びます。",
      fields: [{ key: "alarm_mode", label: "お知らせを出すタイミング", type: "segment", options: ALARM }],
    },
  ],
};

export const PRICING_FORM: FormDef = {
  label: "料金計算（サービス料・税・丸め）",
  intro: "ここを変えると、次の会計の見積から新しい計算になります。確定済みの会計は変わりません。営業中の伝票の金額は、会計前なら新しい設定で計算し直されます。",
  blocks: [
    {
      title: "料金の単位・消費税",
      fields: [
        {
          key: "price_basis",
          label: "セット料金の単位",
          type: "select",
          options: [
            { value: "per_person", label: "1人単位（人数分）" },
            { value: "per_group", label: "1組単位" },
          ],
        },
        { key: "default_tax_rate", label: "標準税率（%）", type: "money" },
        { key: "prices_include_tax", label: "価格は税込（内税）", type: "toggle" },
      ],
    },
    {
      title: "サービス料",
      fields: [
        { key: "service_charge_enabled", label: "サービス料をかける", type: "toggle", wide: true },
        {
          key: "service_charge_rate",
          label: "サービス料率（%・標準）",
          type: "money",
          wide: true,
          hint: "支払方法を選ぶ前の金額（ホール・卓詳細）と、キャストのバックの計算に使います。下の支払方法別の料率が空欄の支払方法もこの料率です。",
        },
        { key: "service_charge_rate_cash", label: "現金で払うときのサービス料率（%）", type: "moneyOrNull", placeholder: "空欄 = 標準の料率" },
        {
          key: "service_charge_rate_card",
          label: "カードで払うときのサービス料率（%）",
          type: "moneyOrNull",
          placeholder: "空欄 = 標準の料率",
          hint: "現金＋カードで払うときも、会計全体にこの料率をかけます。決済端末に送る金額もこの料率です。",
        },
        { key: "service_charge_rate_receivable", label: "ツケのときのサービス料率（%）", type: "moneyOrNull", placeholder: "空欄 = 標準の料率" },
        {
          key: "service_charge_target",
          label: "サービス料の対象",
          type: "select",
          options: [
            { value: "all", label: "全明細" },
            { value: "course_only", label: "セット・延長・コース変更のみ" },
            { value: "products_only", label: "商品のみ" },
          ],
        },
        {
          key: "service_charge_order",
          label: "サービス料と消費税の順序（価格が税抜のとき）",
          type: "select",
          options: [
            { value: "before_tax", label: "税抜金額にかけ、サービス料にも消費税をかける" },
            { value: "after_tax", label: "税込金額にかけ、サービス料には消費税をかけない" },
          ],
        },
        { key: "service_charge_after_discount", label: "値引き後の金額にサービス料をかける", type: "toggle" },
      ],
    },
    {
      title: "カード払いの手数料",
      fields: [
        {
          key: "card_fee_rate",
          label: "カード払いの手数料（%）",
          type: "money",
          testId: "card-fee-rate",
          hint: "TAX・サービス料込みの請求額に上乗せします。現金＋カードはカードで払う分だけ。会計画面の「手数料を外す」で会計ごとに外せます。0 = 手数料なし。",
        },
      ],
    },
    {
      title: "端数処理",
      intro: "それぞれ「何円単位で」「切り捨て・切り上げ・四捨五入」するかを決めます。1円単位は 1円未満の端数の処理です（合計の 1円単位は丸めない）。",
      fields: [
        { key: "service_charge_rounding_unit", label: "サービス料の端数（何円単位で）", type: "select", options: ROUND_UNIT },
        { key: "service_charge_rounding", label: "サービス料の端数の処理", type: "select", options: ROUND },
        { key: "tax_rounding_unit", label: "消費税の端数（何円単位で）", type: "select", options: ROUND_UNIT },
        { key: "tax_rounding", label: "消費税の端数の処理", type: "select", options: ROUND },
        { key: "total_rounding_unit", label: "合計の丸め単位（1円単位 = 丸めない）", type: "select", options: ROUND_UNIT },
        { key: "total_rounding_mode", label: "合計の丸め方", type: "select", options: ROUND },
      ],
    },
    {
      title: "入店画面の刻み",
      fields: [
        { key: "entry_price_step", label: "入店・延長で料金を選ぶ刻み（円）", type: "int", hint: "入店画面のセットの料金と、延長の確認画面の料金を横にスワイプしたときに、何円ずつ変わるか。" },
        { key: "entry_minutes_step", label: "入店・延長で時間を選ぶ刻み（分）", type: "int", hint: "入店画面のセットの時間と、延長の確認画面の時間を横にスワイプしたときに、何分ずつ変わるか。入店では 0 分 = 時間無制限も選べます。" },
      ],
    },
  ],
};

const CLOCK_ROUND: Option[] = [
  { value: "ceil", label: "切り上げ（遅いほうへ）" },
  { value: "floor", label: "切り捨て（早いほうへ）" },
];

export const WAGE_TIME_FORM: FormDef = {
  label: "勤怠・時給の計算",
  intro: "時給 × 勤務時間の「勤務時間」を、出勤・退勤の時刻を何分単位にそろえて数えるかを決めます。出勤・退勤の記録（押した時刻）は変わりません。",
  blocks: [
    {
      title: "時給を計算する時刻の単位",
      fields: [
        {
          key: "wage_time_unit",
          label: "出勤・退勤の時刻をそろえる単位",
          type: "segment",
          numeric: true,
          options: [
            { value: "1", label: "1分（分給）" },
            { value: "5", label: "5分" },
            { value: "10", label: "10分" },
            { value: "15", label: "15分" },
            { value: "30", label: "30分" },
          ],
        },
        { key: "wage_clock_in_rounding", label: "出勤の時刻", type: "segment", options: CLOCK_ROUND, showIf: (r) => Number(r.wage_time_unit) > 1 },
        { key: "wage_clock_out_rounding", label: "退勤の時刻", type: "segment", options: CLOCK_ROUND, showIf: (r) => Number(r.wage_time_unit) > 1 },
      ],
      example: (r) => {
        const unit = Number(r.wage_time_unit) || 1;
        const cin = alignMinutes(20 * 60 + 3, unit, String(r.wage_clock_in_rounding));
        const cout = alignMinutes(25 * 60 + 10, unit, String(r.wage_clock_out_rounding));
        const worked = Math.max(cout - cin, 0);
        return unit <= 1
          ? `例: 出勤 20:03・退勤 1:10 → 押した時刻のまま ${span(worked)} で計算。`
          : `例: 出勤 20:03・退勤 1:10 → ${hhmm(cin)}〜${hhmm(cout)} の ${span(worked)} で計算（記録は 20:03〜1:10 のまま）。`;
      },
    },
  ],
};

/** 時給の計算の下に出す注意書きと、時給そのものの設定への案内 */
export function WageTimeNotes() {
  const { can } = useSession();
  return (
    <div className="card-2 space-y-2 text-sm">
      <p>
        変えると、勤務中の人とこのあと出勤する人から新しい決まりで計算します。<strong>退勤済みの勤務の計算は変わりません</strong>（お渡し済みの金額がずれないようにするため）。
        休憩は、記録した分数をそのまま引きます。
      </p>
      <p>退勤の時刻は、いまより先の時刻（見込み）でも入れられます。レジを締める前に、勤怠の「直す」で退勤の時刻を入れてください（24 時間先まで）。</p>
      {can("employees.view") && (
        <p>
          1 人ずつの時給は{" "}
          <Link href="/employees" className="underline font-semibold">
            従業員管理
          </Link>{" "}
          で設定します。
        </p>
      )}
    </div>
  );
}

// ---- 日払い・控除 ---------------------------------------------------------------

const PAYOUT_KEYS = ["withholding_enabled", "daily_pay_custom", "payout_rounding_unit", "payout_deductions"] as const;

/** 日払い（お渡し）: 源泉所得税を差し引くか、その日に額を決めるか、お渡しのときにチェックして引く控除（備品代など） */
export function PayoutPane({ onDirty }: { onDirty?: (dirty: boolean) => void }) {
  const { can } = useSession();
  const canDecideTax = can("tax.decide");
  const { st, form, set, save, busy, error, dirty, canEdit } = useStoreSettingsForm(PAYOUT_KEYS, "日払い・控除", onDirty);
  const f = form as Pick<StoreSettings, (typeof PAYOUT_KEYS)[number]> | null;
  const items = f?.payout_deductions ?? [];
  const update = (i: number, patch: Partial<PayoutDeductionItem>) => set({ payout_deductions: items.map((x, j) => (j === i ? { ...x, ...patch } : x)) });
  return (
    <SettingsPane title="日払い・控除" footer={<SaveFooter busy={busy} dirty={dirty} error={error} canEdit={canEdit} onSave={() => save()} />}>
      <ErrorBox error={st.error} onRetry={() => st.reload(false)} />
      {!f && <Spinner />}
      {f && (
        <>
          <div className="card-2 space-y-3">
            <h3 className="font-bold text-lg">日払い（お渡し）</h3>
            {canDecideTax ? (
              <Toggle checked={f.withholding_enabled} onChange={(v) => set({ withholding_enabled: v })} label="源泉所得税を差し引く" />
            ) : (
              <div className="card-2">源泉所得税: {f.withholding_enabled ? "差し引く" : "差し引かない"}（変更は経営者のみ）</div>
            )}
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              オフの間は、お渡しのときに源泉所得税を計算・差し引きせず、報酬をそのまま渡します（税務区分の確認待ちの表示も出ません）。オンにすると、それ以降のお渡しから「キャスト契約・税務区分」の設定に従って差し引きます。
            </p>
            {canEdit ? (
              <Toggle checked={f.daily_pay_custom} onChange={(v) => set({ daily_pay_custom: v })} label="日払いの額を、その日に決める（残りは月末に締めて翌月に渡す）" />
            ) : (
              <div className="card-2">日払いの額: {f.daily_pay_custom ? "その日に決める（残りは月末締め）" : "その日の全額を渡す"}</div>
            )}
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              オフ（これまでどおり）は、退勤した人にその日の報酬の全額を渡します。オンにすると、「給与・支払い」の「本日のお渡し」で、その日に渡す額を入れて渡します。
              渡さない日があってもかまいません（お渡し待ち・レジ締めの「未渡し」に出ません）。渡せるのは今月の残り（報酬の累計 − 渡した額）までで、数日分をまとめて渡すこともできます。
              月末の残りは、翌月に「支払集計・締め払い」で期間を「先月」にして渡します。キャスト契約で「月払い」「日払い＋締め払い（1日の額を決める）」にしている人は、契約のままです。
            </p>
            <Field label="お渡し額の端数">
              <select className="input" value={String(f.payout_rounding_unit)} onChange={(e) => set({ payout_rounding_unit: Number(e.target.value) })} disabled={!canEdit}>
                <option value="1">切り捨てない（1円単位で渡す）</option>
                <option value="10">10円未満を切り捨てる</option>
                <option value="100">100円未満を切り捨てる</option>
              </select>
            </Field>
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              源泉所得税・控除を引いたあとのお渡し額の端数です。「10円未満を切り捨てる」にすると、控除を引いて 7,848円になる人には 7,840円を渡し、切り捨てた 8円は「端数」として控除の記録に残ります（お渡し待ちに残りません）。
              日払いの「渡した」と締め払いにかかります。「金額を変えて渡す」で額を打ったとき・その日に額を決める日払いは、打った額のまま渡します。
            </p>
          </div>
          <div className="card-2 space-y-3">
            <div className="flex items-center gap-2">
              <h3 className="font-bold text-lg">お渡しのときに引く控除</h3>
              {canEdit && items.length < 10 && (
                <button className="btn btn-sm ml-auto" onClick={() => set({ payout_deductions: [...items, { code: "", label: "", percent: "", default_on: false }] })}>
                  ＋ 控除を追加
                </button>
              )}
            </div>
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              備品代・厚生費など、報酬（時給×勤務時間＋送り＋バック）に対する割合で引く項目です。日払いはその日の報酬、月払いの人の締め払いは期間の報酬にかかります。
              お渡し・締め払いの画面にチェック欄が出て、チェックを入れたときだけ引きます。「最初からチェック」にすると、チェックが入った状態で表示します（外せます）。
            </p>
            {items.length === 0 && <p style={{ color: "var(--color-muted)" }}>控除の項目はありません。</p>}
            {items.map((d, i) => (
              <div key={d.code || `new-${i}`} className="grid grid-cols-1 md:grid-cols-[2fr_1fr_1.5fr_auto] gap-2 items-end">
                <Field label="名目">
                  <input className="input" placeholder="備品代" maxLength={20} value={d.label} onChange={(e) => update(i, { label: e.target.value })} disabled={!canEdit} />
                </Field>
                <Field label="割合（%）">
                  <input className="input num" inputMode="decimal" placeholder="10" value={d.percent} onChange={(e) => update(i, { percent: e.target.value.replace(/[^0-9.]/g, "") })} disabled={!canEdit} />
                </Field>
                <Toggle checked={d.default_on} onChange={(v) => canEdit && update(i, { default_on: v })} label="最初からチェック" />
                {canEdit && (
                  <button className="btn btn-sm btn-ghost" onClick={() => set({ payout_deductions: items.filter((_, j) => j !== i) })}>
                    削除
                  </button>
                )}
              </div>
            ))}
          </div>
        </>
      )}
    </SettingsPane>
  );
}

// ---- 無制限への変更 -------------------------------------------------------------

const UNLIMITED_KEYS = ["default_unlimited_course", "unlimited_change_mode", "unlimited_change_price", "unlimited_change_after_ext_mode", "unlimited_change_after_ext_price"] as const;

export function UnlimitedPane({ onDirty }: { onDirty?: (dirty: boolean) => void }) {
  const { st, form, set, save, busy, error, dirty, canEdit } = useStoreSettingsForm(UNLIMITED_KEYS, "無制限への変更", onDirty);
  const courses = useLoad<Course[]>("/api/store/courses?active=1");
  const f = form as Pick<StoreSettings, (typeof UNLIMITED_KEYS)[number]> | null;
  const unlimitedCourses = (courses.data ?? []).filter((c) => c.duration_minutes === null);
  return (
    <SettingsPane
      title="無制限への変更"
      footer={<SaveFooter busy={busy} dirty={dirty} error={error} canEdit={canEdit} onSave={() => f && save({ ...f, unlimited_change_price: f.unlimited_change_price || null, unlimited_change_after_ext_price: f.unlimited_change_after_ext_price || null })} />}
    >
      <p style={{ color: "var(--color-muted)" }}>時間制のセットから時間無制限へ変えるときの料金です。未設定のままでは「無制限へ変更」の操作はエラーになります（0円として処理はしません）。</p>
      <ErrorBox error={st.error || courses.error} onRetry={() => st.reload(false)} />
      {!f && <Spinner />}
      {f && (
        <div className="card-2 grid grid-cols-1 lg:grid-cols-2 gap-3">
          <Field label="変更先の無制限コース">
            <select className="input" value={f.default_unlimited_course ?? ""} onChange={(e) => set({ default_unlimited_course: e.target.value ? Number(e.target.value) : null })} disabled={!canEdit}>
              <option value="">未設定</option>
              {unlimitedCourses.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}（{yen(c.price)}）
                </option>
              ))}
            </select>
          </Field>
          <Field label="変更料金の決め方">
            <select className="input" value={f.unlimited_change_mode} onChange={(e) => set({ unlimited_change_mode: e.target.value })} disabled={!canEdit}>
              <option value="unset">未設定（変更操作を拒否）</option>
              <option value="fixed">固定額</option>
              <option value="difference">無制限コース料金との差額</option>
            </select>
          </Field>
          {f.unlimited_change_mode === "fixed" && (
            <Field label="固定額（円・1人または1組あたり）">
              <input className="input num" inputMode="numeric" value={String(f.unlimited_change_price ?? "").replace(/\.00$/, "")} onChange={(e) => set({ unlimited_change_price: e.target.value.replace(/[^\d]/g, "") })} disabled={!canEdit} />
            </Field>
          )}
          <Field label="延長後に無制限へ変更するときの料金">
            <select className="input" value={f.unlimited_change_after_ext_mode} onChange={(e) => set({ unlimited_change_after_ext_mode: e.target.value })} disabled={!canEdit}>
              <option value="unset">未設定（変更操作を拒否）</option>
              <option value="same_as_change">通常の変更料金と同じ</option>
              <option value="fixed">固定額</option>
              <option value="difference">無制限料金と支払済み（セット＋延長）との差額（負なら0）</option>
            </select>
          </Field>
          {f.unlimited_change_after_ext_mode === "fixed" && (
            <Field label="延長後の固定額（円）">
              <input
                className="input num"
                inputMode="numeric"
                value={String(f.unlimited_change_after_ext_price ?? "").replace(/\.00$/, "")}
                onChange={(e) => set({ unlimited_change_after_ext_price: e.target.value.replace(/[^\d]/g, "") })}
                disabled={!canEdit}
              />
            </Field>
          )}
        </div>
      )}
    </SettingsPane>
  );
}

// ---- バック確定の既定タイミング（バック設定の上に出す 1 項目） ---------------------------

const BACK_TIMING_KEYS = ["default_back_confirm_timing"] as const;

export function BackTimingCard({ onDirty }: { onDirty?: (dirty: boolean) => void }) {
  const { form, set, save, busy, error, dirty, canEdit } = useStoreSettingsForm(BACK_TIMING_KEYS, "バック確定のタイミング", onDirty);
  if (!form) return null;
  return (
    <div className="card space-y-2">
      <div className="flex flex-wrap items-end gap-3">
        <div style={{ minWidth: 280 }}>
          <Field label="バック確定の既定タイミング（個別ルールで上書き可）">
            <select className="input" value={String(form.default_back_confirm_timing ?? "")} onChange={(e) => set({ default_back_confirm_timing: e.target.value })} disabled={!canEdit || busy}>
              <option value="order">注文時</option>
              <option value="checkout">会計確定時</option>
              <option value="payment">入金完了時（未収回収まで未確定）</option>
            </select>
          </Field>
        </div>
        {canEdit && (
          <button className="btn btn-primary" onClick={() => save()} disabled={busy || !dirty}>
            {busy ? "保存中…" : "決定"}
          </button>
        )}
      </div>
      {error && (
        <p className="font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
          {error}
        </p>
      )}
    </div>
  );
}

// ---- 会計の取消（暗証番号） -----------------------------------------------------------

/** 会計取消の 4 桁の暗証番号。店舗タブレットは店長の共有アカウントなので、設定・変更はオーナーだけ */
export function VoidPinSection() {
  const { store } = useSession();
  const st = useLoad<StoreSettings>("/api/store/settings", [], { refetchOnFocus: false });
  const isOwner = !!store && ["owner", "admin", "operator"].includes(store.role);
  const [pin, setPin] = useState("");
  const [pin2, setPin2] = useState("");
  const [err, setErr] = useState<unknown>(null);
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  if (!st.data) return st.error ? <ErrorBox error={st.error} onRetry={() => st.reload(false)} /> : <Spinner />;
  const isSet = !!st.data.void_pin_set;
  const tabletLogged = !!st.data.tablet_void_logged;
  async function put(value: string) {
    setBusy(true);
    setErr(null);
    setMsg("");
    try {
      const r = await api<{ void_pin_set: boolean }>("/api/store/void-pin", { method: "PUT", body: { pin: value } });
      st.setData({ ...(st.data as StoreSettings), void_pin_set: r.void_pin_set });
      setMsg(r.void_pin_set ? "暗証番号を設定しました" : "暗証番号を解除しました");
      setPin("");
      setPin2("");
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(false);
    }
  }
  const ok = /^\d{4}$/.test(pin) && pin === pin2;
  return (
    <section className="card space-y-3">
      <h2 className="font-bold">会計の取消（暗証番号）</h2>
      <p className="text-sm" style={{ color: "var(--color-muted)" }}>
        「売上・会計履歴」で会計を取り消すときに入れる 4 桁の番号です。取消は理由を聞かず、会計の記録ごと消して伝票を会計前に戻します。
        {tabletLogged
          ? "会社オーナーの PC からの取消は操作履歴にも削除履歴にも残しません。タブレット・店長・スタッフなどオーナー以外からの取消は、操作履歴と削除履歴に残ります（卓からの取消も残ります）。"
          : "会社オーナーの PC とタブレットからの取消は、操作履歴にも削除履歴にも残しません。店長・スタッフなど、ほかのアカウントの PC からの取消は残ります（卓からの取消も残ります）。"}
        5 回続けて間違えると 10 分間取消できなくなります。番号が未設定の間は取消できません。
      </p>
      <div className="card-2">状態: {isSet ? "設定済み" : "未設定（取消できません）"}</div>
      {isOwner ? (
        <div className="flex flex-wrap items-end gap-3">
          <Field label={isSet ? "新しい暗証番号（4 桁）" : "暗証番号（4 桁）"}>
            <input className="input num" style={{ maxWidth: 140 }} type="password" inputMode="numeric" autoComplete="new-password" maxLength={4} value={pin} onChange={(e) => setPin(e.target.value.replace(/[^0-9]/g, ""))} />
          </Field>
          <Field label="確認のためもう一度">
            <input className="input num" style={{ maxWidth: 140 }} type="password" inputMode="numeric" autoComplete="new-password" maxLength={4} value={pin2} onChange={(e) => setPin2(e.target.value.replace(/[^0-9]/g, ""))} />
          </Field>
          <button className="btn btn-primary" disabled={busy || !ok} onClick={() => put(pin)}>
            {isSet ? "変更する" : "設定する"}
          </button>
          {isSet && (
            <button className="btn btn-ghost" disabled={busy} onClick={() => put("")}>
              解除する
            </button>
          )}
        </div>
      ) : (
        <p className="text-sm">設定・変更はオーナーだけができます。</p>
      )}
      {pin2.length === 4 && pin !== pin2 && <p className="text-sm" style={{ color: "var(--color-danger)" }}>2 つの番号が一致しません。</p>}
      {msg && <p className="text-sm font-semibold">{msg}</p>}
      <ErrorBox error={err} />
    </section>
  );
}
