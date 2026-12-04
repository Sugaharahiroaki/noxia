"use client";

import { useState } from "react";
import type { BackApiRow } from "@/components/DesignationSettings";
import { Empty, ErrorBox, Field, Modal, PageHeader, SaveStatus, Spinner, Toggle, type SaveState } from "@/components/ui";
import { api, newIdempotencyKey } from "@/lib/api";
import { EMPLOYEE_ROLE_LABELS, fmtDate, isOwnerRole, yen } from "@/lib/format";
import { useSession } from "@/lib/session";
import { useTx } from "@/lib/terms";
import type { Employee } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";

type Wages = {
  current: string;
  /** いまの送り 1 件の額（空 = 送りの報酬なし） */
  current_send: string;
  history: { id: number; hourly_wage: string; per_send_amount: string; effective_from: string; note: string; created_by_name: string; created_at: string }[];
};
/** 従業員 1 人の「会計の%」のバック（/api/staff/employees/:id/designation-backs）。store は店舗の設定 */
type EmpBackRow = {
  target: string;
  kind: string;
  calc_type: "fixed" | "percent" | null;
  value: string | null;
  rule_id: number | null;
  effective_from: string | null;
  store: { mode: "none" | "fixed" | "percent" | "per_cast"; value: string | null; subtotal_basis: string; split_mode: string; include_discount: boolean };
};
const BASIS_TEXT: Record<string, string> = { set_extension: "セット＋延長", subtotal: "会計（TAX前）", total: "会計（TAX込み）" };
const SPLIT_TEXT: Record<string, string> = { equal: "人数で割る", half_each: "全員に半分", full_each: "全員に全額" };
const pct = (v: string | null | undefined) => (v === null || v === undefined ? "" : String(Number(v)));

/** 一覧と編集に出す「時給」「支払い方」（/api/staff/employee-setup）。見る権限のない部分は項目ごと来ない */
type SetupWage = { hourly_wage: string; per_send_amount: string; effective_from: string };
type SetupPay = { contract_id: number | null; payment_method: string; daily_pay_amount: string | null; contract_type: string | null; start_date: string | null };
type SetupRow = { employee_id: number; wage?: SetupWage | null; wage_next?: SetupWage | null; pay?: SetupPay };
type SetupList = { business_date: string; daily_pay_custom: boolean; rows: SetupRow[] };
type SetupMeta = { ready: boolean; businessDate: string; dailyPayCustom: boolean };

/** 支払い方（契約の支払方法）。契約のまだ無い人は「日払い」と同じ扱い */
const PAY_METHODS: { value: string; label: string; hint: string }[] = [
  { value: "daily_cash", label: "日払い", hint: "その日の分を、その日にレジの現金から渡します。" },
  { value: "monthly_cash", label: "月払い（現金）", hint: "毎日のお渡しはしません。月末に締めて、現金で渡します。" },
  { value: "monthly_bank", label: "月払い（振込）", hint: "毎日のお渡しはしません。月末に締めて、振り込みます。" },
  { value: "mixed", label: "日払い＋締め払い", hint: "毎日は決まった額だけ渡し、残りは締めで渡します。" },
];
const CUSTOM_DAILY_HINT = "この店舗は「日払いの額をその日に決める」設定です。その日に決めた額を渡し、残りは月末に締めます。";
const CONTRACT_TYPES: { value: string; label: string }[] = [
  { value: "outsourcing", label: "業務委託" },
  { value: "employment", label: "雇用" },
  { value: "other", label: "その他" },
];
const num = (v: string | null | undefined) => (v === null || v === undefined || v === "" ? "" : String(Number(v)));

/** 一覧の「支払い方」の文字 */
function payText(pay: SetupPay | undefined, custom: boolean): string {
  const m = pay?.payment_method || "daily_cash";
  if (m === "mixed") return `日払い＋締め（1日 ${yen(pay?.daily_pay_amount)}）`;
  if (m === "daily_cash") return custom ? "日払い（額はその日に決める）" : "日払い";
  return PAY_METHODS.find((p) => p.value === m)?.label ?? "その他";
}

export default function EmployeesPage() {
  const { can, store } = useSession();
  const tx = useTx();
  const [showCompany, setShowCompany] = useState(false);
  const query = showCompany ? "?company=1" : "";
  const list = useLoad<Employee[]>(`/api/staff/employees${query}`);
  // 時給・支払い方（見る権限のある部分だけ返ってくる）
  const setup = useLoad<SetupList>(`/api/staff/employee-setup${query}`);
  const setupOf = new Map((setup.data?.rows ?? []).map((r) => [r.employee_id, r]));
  const meta: SetupMeta = { ready: !!setup.data, businessDate: setup.data?.business_date ?? "", dailyPayCustom: setup.data?.daily_pay_custom ?? false };
  const canSeeBacks = can("backs.rules.view");
  const backs = useLoad<{ business_date: string; backs: BackApiRow[] }>(canSeeBacks ? "/api/staff/designation-backs" : null);
  const [editing, setEditing] = useState<Employee | "new" | null>(null);
  const [loginFor, setLoginFor] = useState<Employee | null>(null);
  const [wageFor, setWageFor] = useState<Employee | null>(null);
  const [save, setSave] = useState<SaveState>({ kind: "idle" });
  const canEdit = can("employees.edit");
  const canWage = can("wages.view");
  const canPay = can("contracts.edit") || can("tax.view");
  const isOwner = store?.role === "owner" || store?.role === "admin" || store?.role === "operator";
  // 呼びのバック: 店舗の設定（1 回ごと・会計の%）と、従業員ごとに入れた % がある人。
  // 呼びを使う店舗で、店舗共通の会計の%バックがない（なし）か、誰かに % が入っているときだけ一覧に列を出す
  const yobiUnit = backs.data?.backs.find((b) => b.target === "yobi");
  const yobiBill = backs.data?.backs.find((b) => b.target === "yobi_subtotal");
  const yobiPersonal = new Map((yobiBill?.personal ?? []).map((p) => [p.employee_id, p]));
  const showYobiColumn = !!yobiBill && yobiBill.enabled !== false && (yobiBill.mode === "none" || yobiBill.mode === "per_cast" || yobiPersonal.size > 0);
  const yobiBack = tx("呼び") + "バック";
  const muted = { color: "var(--color-muted)" };

  return (
    <div className="space-y-4">
      <PageHeader
        title="従業員管理"
        subtitle="名前・役割・時給・支払い方（日払い／月払い）・バックを、「編集」の 1 画面でまとめて登録します。退職にしても、過去の売上・勤怠・支払いの記録は残ります。"
        actions={
          <>
            <SaveStatus state={save} />
            {isOwner && (
              <button className={`btn btn-sm ${showCompany ? "btn-primary" : ""}`} onClick={() => setShowCompany((v) => !v)}>
                {showCompany ? "この店舗の配属のみ" : "会社の全従業員を表示"}
              </button>
            )}
            {canEdit && (
              <button className="btn btn-primary" onClick={() => setEditing("new")}>
                ＋ 従業員を追加
              </button>
            )}
          </>
        }
      />
      <ErrorBox error={list.error || setup.error} onRetry={() => Promise.all([list.reload(false), setup.reload(false)])} />
      {list.loading && <Spinner />}
      {list.data?.length === 0 && <Empty>従業員が登録されていません</Empty>}
      <div className="card scroll-x">
        <table className="table">
          <thead>
            <tr>
              <th>表示名</th>
              <th>氏名</th>
              <th>役割</th>
              {canWage && <th className="whitespace-nowrap">時給</th>}
              {canPay && <th className="whitespace-nowrap">支払い方</th>}
              {showYobiColumn && <th className="whitespace-nowrap">{yobiBack}</th>}
              {showCompany && <th>配属店舗</th>}
              <th className="whitespace-nowrap">入店日 / 退職日</th>
              <th>在籍</th>
              <th>ログイン</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {list.data?.map((e) => {
              const s = setupOf.get(e.id);
              const owner = isOwnerRole(e.this_store_role);
              return (
                <tr key={e.id} style={{ opacity: e.is_active ? 1 : 0.55 }}>
                  <td className="font-semibold whitespace-nowrap">{e.display_name}</td>
                  <td className="whitespace-nowrap">{e.full_name}</td>
                  <td className="whitespace-nowrap">{e.this_store_role ? (EMPLOYEE_ROLE_LABELS[e.this_store_role] ?? e.this_store_role) : <span style={muted}>未配属</span>}</td>
                  {canWage && (
                    <td className="num whitespace-nowrap" data-testid={`wage-${e.id}`}>
                      {/* 読み込みが済むまでは「未設定」と出さない（追加した直後に一瞬「未設定」と見えないように） */}
                      {owner || !e.this_store_role || !s ? (
                        <span style={muted}>—</span>
                      ) : s.wage ? (
                        <>
                          {yen(s.wage.hourly_wage)}
                          {Number(s.wage.per_send_amount) > 0 && (
                            <span className="text-xs ml-1" style={muted}>
                              送り {yen(s.wage.per_send_amount)}
                            </span>
                          )}
                        </>
                      ) : (
                        <span className="badge badge-warn">未設定</span>
                      )}
                    </td>
                  )}
                  {canPay && (
                    <td className="text-sm whitespace-nowrap" data-testid={`pay-${e.id}`}>
                      {owner || !s ? <span style={muted}>—</span> : payText(s.pay, meta.dailyPayCustom)}
                    </td>
                  )}
                  {showYobiColumn && (
                    <td className="num whitespace-nowrap" data-testid={`yobi-back-${e.id}`}>
                      {yobiPersonal.get(e.id) ? (
                        <span className="badge badge-accent">
                          {yobiPersonal.get(e.id)!.calc_type === "percent" ? `${pct(yobiPersonal.get(e.id)!.value)}%` : yen(yobiPersonal.get(e.id)!.value)}
                        </span>
                      ) : (
                        <span style={muted}>{yobiBill?.mode === "percent" || yobiBill?.mode === "fixed" ? "店舗共通" : "なし"}</span>
                      )}
                    </td>
                  )}
                  {showCompany && (
                    <td className="text-sm">
                      {e.assignments
                        .filter((a) => a.is_active)
                        .map((a) => `${a.store_name}（${EMPLOYEE_ROLE_LABELS[a.role] ?? a.role}）`)
                        .join("、") || "—"}
                    </td>
                  )}
                  <td className="text-sm num whitespace-nowrap">
                    {fmtDate(e.hired_on)} / {fmtDate(e.left_on)}
                  </td>
                  <td>{e.is_active ? <span className="badge badge-ok">在籍</span> : <span className="badge">退職</span>}</td>
                  <td>{e.user_username ? <span className={`badge ${e.login_enabled ? "badge-accent" : ""}`}>{e.user_username}{e.login_enabled ? "" : "（無効）"}</span> : <span style={muted}>なし</span>}</td>
                  <td className="whitespace-nowrap">
                    {canEdit && (
                      <button className="btn btn-sm" onClick={() => setEditing(e)}>
                        編集
                      </button>
                    )}{" "}
                    {canEdit && (
                      <button className="btn btn-sm" onClick={() => setLoginFor(e)}>
                        ログイン
                      </button>
                    )}{" "}
                    {/* 時給は「編集」の中。編集できない人（見るだけ）には、これまでの時給の画面を出す */}
                    {!canEdit && canWage && (
                      <button className="btn btn-sm" onClick={() => setWageFor(e)}>
                        時給
                      </button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {editing && (
        <EmployeeModal
          employee={editing === "new" ? null : editing}
          setup={editing === "new" ? undefined : setupOf.get(editing.id)}
          meta={meta}
          yobi={canSeeBacks ? { unit: yobiUnit, bill: yobiBill, canEdit: can("backs.rules.edit") } : null}
          onClose={() => setEditing(null)}
          onSaved={async () => {
            setEditing(null);
            await Promise.all([list.reload(), setup.reload(), canSeeBacks ? backs.reload() : Promise.resolve()]);
          }}
          setSave={setSave}
        />
      )}
      {loginFor && (
        <LoginModal
          employee={loginFor}
          onClose={() => setLoginFor(null)}
          onSaved={async () => {
            setLoginFor(null);
            await list.reload();
          }}
          setSave={setSave}
        />
      )}
      {wageFor && <WageModal employee={wageFor} onClose={() => setWageFor(null)} canEdit={can("wages.edit")} setSave={setSave} />}
    </div>
  );
}

type YobiProps = { unit: BackApiRow | undefined; bill: BackApiRow | undefined; canEdit: boolean } | null;

/** 店舗の呼びのバックの設定を、従業員の画面向けの 1 文にする（% を入れたらどうなるか） */
function yobiStoreText(yobi: string, unit: BackApiRow | undefined, bill: BackApiRow | undefined): string {
  if (bill?.enabled === false) return `${yobi}は店舗設定で「使わない」なので、% を入れても付きません（入店・卓の画面に${yobi}が出ません）。`;
  const cond = bill ? `${BASIS_TEXT[bill.subtotal_basis] ?? bill.subtotal_basis}の%・複数人は${SPLIT_TEXT[bill.split_mode] ?? bill.split_mode}` : "";
  if (bill?.mode === "percent") return `店舗共通は会計の ${pct(bill.value)}%（${cond}）。入れると、この人だけこちらが優先されます。空欄は店舗共通の %。`;
  if (bill?.mode === "fixed") return `店舗共通は 1 会計 ${yen(bill.value)}。入れると、この人だけこちらが優先されます。`;
  const extra = unit?.mode === "fixed" ? `（店舗共通の ${yobi} 1 回 ${yen(unit.value)} に足して付きます）` : "";
  return `店舗共通のバックはなし。入れた人だけ、この % で付きます${extra}（${cond}）。空欄は付きません。`;
}

/** 時給の履歴（押したときだけ読む） */
function WageHistory({ employeeId }: { employeeId: number }) {
  const [open, setOpen] = useState(false);
  const q = useLoad<Wages>(open ? `/api/staff/employees/${employeeId}/wages` : null);
  return (
    <div>
      <button type="button" className="btn btn-sm btn-ghost" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        {open ? "履歴を閉じる" : "これまでの時給を見る"}
      </button>
      {open && q.loading && <Spinner />}
      {open && <ErrorBox error={q.error} onRetry={() => q.reload(false)} />}
      {open && q.data && (
        <table className="table num text-sm mt-1" data-testid="wage-history">
          <thead>
            <tr>
              <th>いつから</th>
              <th>時給</th>
              <th>送り 1件</th>
              <th>登録者</th>
            </tr>
          </thead>
          <tbody>
            {q.data.history.map((h) => (
              <tr key={h.id}>
                <td>{fmtDate(h.effective_from)}</td>
                <td>{yen(h.hourly_wage)}</td>
                <td>{Number(h.per_send_amount) > 0 ? yen(h.per_send_amount) : "—"}</td>
                <td>{h.created_by_name}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

/**
 * 従業員 1 人の登録・変更。名前と役割・時給・支払い方・バック・在籍を 1 画面で入れて、「保存」1 回で全部保存する
 * （/api/staff/employee-setup。変えた部分だけ送る）。時給・支払い方・バックの欄は、見られる人にだけ出す。
 */
function EmployeeModal({
  employee,
  setup,
  meta,
  yobi,
  onClose,
  onSaved,
  setSave,
}: {
  employee: Employee | null;
  /** この人の今の時給・支払い方（追加のときは無い） */
  setup: SetupRow | undefined;
  meta: SetupMeta;
  /** 呼びのバックを見られる人だけ（backs.rules.view）。店舗の設定と、変えられるか（backs.rules.edit） */
  yobi: YobiProps;
  onClose: () => void;
  onSaved: () => Promise<void>;
  setSave: (s: SaveState) => void;
}) {
  const { store, can } = useSession();
  const tx = useTx();
  const yobiName = tx("呼び");
  const existing = employee?.assignments.find((a) => a.store === store?.id);
  const [form, setForm] = useState({
    display_name: employee?.display_name ?? "",
    full_name: employee?.full_name ?? "",
    hired_on: employee?.hired_on ?? "",
    left_on: employee?.left_on ?? "",
    is_active: employee?.is_active ?? true,
    note: employee?.note ?? "",
    role: existing?.role ?? "cast",
    assigned: existing ? existing.is_active : true,
  });
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  // 役割がオーナーの人は出勤・退勤を押さず、バックも付かないので、時給・支払い方・バックの欄を出さない（入っている値は消さない）
  const ownerRole = isOwnerRole(form.role);
  // 今の値が読めているときだけ、時給・支払い方の欄を出す（読めていないのに上書きしない）
  const loaded = !employee || meta.ready;

  // --- 時給（この店舗） ---
  const curWage = setup?.wage ?? null;
  const showWage = can("wages.view") && !ownerRole && loaded;
  const canWageEdit = can("wages.edit");
  const [hourly, setHourly] = useState(num(curWage?.hourly_wage));
  const [send, setSend] = useState(curWage && Number(curWage.per_send_amount) > 0 ? num(curWage.per_send_amount) : "");
  const [wageFrom, setWageFrom] = useState("");
  const wageChanged =
    showWage && canWageEdit && hourly !== "" && (!curWage || Number(hourly) !== Number(curWage.hourly_wage) || Number(send || 0) !== Number(curWage.per_send_amount));

  // --- 支払い方（契約） ---
  const curMethod = setup?.pay?.payment_method || "daily_cash";
  const curType = setup?.pay?.contract_type ?? "outsourcing";
  const showPay = (can("contracts.edit") || can("tax.view")) && !ownerRole && loaded;
  const canPayEdit = can("contracts.edit");
  const [method, setMethod] = useState(curMethod);
  const [dailyAmount, setDailyAmount] = useState(num(setup?.pay?.daily_pay_amount));
  const [contractType, setContractType] = useState(curType);
  const methods = curMethod === "other" ? [...PAY_METHODS, { value: "other", label: "その他", hint: "「キャスト契約・税務区分」の画面で決めた支払方法です。" }] : PAY_METHODS;
  const mixedMissing = method === "mixed" && !(Number(dailyAmount) > 0);
  // 新しい人は、支払い方（契約）も一緒に登録する。いる人は、変えたときだけ
  const payChanged =
    showPay &&
    canPayEdit &&
    (!employee || method !== curMethod || (method === "mixed" && Number(dailyAmount || 0) !== Number(setup?.pay?.daily_pay_amount ?? 0)) || contractType !== curType);

  // --- 呼びのバック（この人の「呼びのある会計の%」）。今の値は従業員 1 人の API から読む（追加のときは空） ---
  const showYobi = !!yobi && (!!employee ? !!existing : true) && !ownerRole;
  const mine = useLoad<{ business_date: string; backs: EmpBackRow[] }>(showYobi && employee ? `/api/staff/employees/${employee.id}/designation-backs` : null);
  const mineRow = mine.data?.backs.find((b) => b.target === "yobi_subtotal");
  const yobiCurrent = mineRow?.calc_type === "percent" ? pct(mineRow.value) : "";
  const [yobiInput, setYobiInput] = useState<string | null>(null);
  const yobiValue = yobiInput ?? yobiCurrent;
  const yobiTooBig = yobiValue !== "" && Number(yobiValue) > 100;
  const yobiLoaded = !employee || !!mine.data;
  // 読めなかったときも、ほかの項目は保存できる（呼びのバックは変えない）
  const yobiReady = !showYobi || yobiLoaded || !!mine.error;
  const yobiChanged = showYobi && !!yobi?.canEdit && yobiLoaded && yobiValue.trim() !== yobiCurrent && !(yobiValue.trim() !== "" && yobiCurrent !== "" && Number(yobiValue) === Number(yobiCurrent));

  async function submit() {
    setBusy(true);
    setErr(null);
    setSave({ kind: "saving" });
    try {
      const name = form.display_name.trim();
      const body: Record<string, unknown> = {
        employee: { display_name: name, full_name: form.full_name.trim() || name, hired_on: form.hired_on || null, left_on: form.left_on || null, is_active: form.is_active, note: form.note },
        role: form.role,
      };
      if (employee) body.assigned = form.assigned;
      if (wageChanged) body.wage = { hourly_wage: hourly, per_send_amount: send || "0", ...(wageFrom ? { effective_from: wageFrom } : {}) };
      if (payChanged) body.pay = { payment_method: method, daily_pay_amount: method === "mixed" ? dailyAmount : null, contract_type: contractType };
      if (yobiChanged) body.backs = [{ target: "yobi_subtotal", value: yobiValue.trim() === "" ? null : yobiValue.trim() }];
      if (employee) await api(`/api/staff/employee-setup/${employee.id}`, { method: "PUT", body });
      else await api("/api/staff/employee-setup", { method: "POST", idempotencyKey: newIdempotencyKey(), body });
      setSave({ kind: "saved" });
      await onSaved();
    } catch (e) {
      setErr(e);
      setSave({ kind: "error", error: e });
    } finally {
      setBusy(false);
    }
  }

  const muted = { color: "var(--color-muted)" };
  const methodHint = method === "daily_cash" && meta.dailyPayCustom ? CUSTOM_DAILY_HINT : methods.find((m) => m.value === method)?.hint;
  return (
    <Modal
      title={employee ? `${employee.display_name} を編集` : "従業員を追加"}
      onClose={onClose}
      wide
      footer={
        <>
          <button className="btn" onClick={onClose}>
            キャンセル
          </button>
          <button className="btn btn-primary" onClick={submit} disabled={busy || !form.display_name.trim() || yobiTooBig || !yobiReady || (payChanged && mixedMissing)}>
            {busy ? "保存中…" : "保存"}
          </button>
        </>
      }
    >
      <ErrorBox error={err} />
      <div className="space-y-3 mt-2">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <Field label="表示名（源氏名など）">
            <input className="input" value={form.display_name} onChange={(e) => setForm({ ...form, display_name: e.target.value })} />
          </Field>
          <Field label="氏名（空欄なら表示名と同じ）">
            <input className="input" value={form.full_name} onChange={(e) => setForm({ ...form, full_name: e.target.value })} />
          </Field>
          <Field label={`この店舗（${store?.name}）での役割`}>
            <select className="input" value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value })}>
              <option value="cast">キャスト</option>
              <option value="staff">スタッフ</option>
              <option value="manager">店舗管理者</option>
              <option value="owner">オーナー</option>
            </select>
          </Field>
          <Field label="入店日">
            <input type="date" className="input" value={form.hired_on} onChange={(e) => setForm({ ...form, hired_on: e.target.value })} />
          </Field>
        </div>
        {ownerRole && (
          <p className="card-2 text-sm" data-testid="owner-role-note">
            オーナーは、出勤・退勤を押しません（出勤・退勤の一覧に出ません）。ドリンクや指名を付けても、この人にバックは付きません（お客様への料金はこれまでどおり付きます）。
            {employee && !isOwnerRole(existing?.role) && " 保存したあとの注文・会計から変わり、それまでの勤怠とバックはそのまま残ります。"}
          </p>
        )}

        {showWage && (
          <section className="card-2 space-y-2" data-testid="setup-wage">
            <div className="font-semibold">
              時給（この店舗）
              {!canWageEdit && <span className="badge badge-warn ml-2">見るだけ（変更はオーナー）</span>}
            </div>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <Field label="時給（円）">
                <input
                  className="input num"
                  inputMode="numeric"
                  placeholder="未設定"
                  value={hourly}
                  disabled={!canWageEdit || busy}
                  onChange={(e) => setHourly(e.target.value.replace(/[^\d]/g, ""))}
                  aria-label="時給（円）"
                />
              </Field>
              <Field label="送り 1件（円・ドライバーだけ）">
                <input
                  className="input num"
                  inputMode="numeric"
                  placeholder="なし"
                  value={send}
                  disabled={!canWageEdit || busy}
                  onChange={(e) => setSend(e.target.value.replace(/[^\d]/g, ""))}
                  aria-label="送り 1件（円）"
                />
              </Field>
              {curWage && canWageEdit && (
                <Field label="いつから（変えるとき）">
                  <input type="date" className="input" value={wageFrom || meta.businessDate} disabled={busy} onChange={(e) => setWageFrom(e.target.value)} aria-label="時給をいつから変えるか" />
                </Field>
              )}
            </div>
            <p className="text-sm" style={muted}>
              {curWage
                ? `いまの時給は ${fmtDate(curWage.effective_from)} から。変えると、選んだ日からあとの勤務に使われます（それより前の勤務は変わりません）。`
                : "はじめて入れる時給は、入店日（もう働いた日があれば最初の勤務日）から使われます。"}
              {send !== "" && Number(send) > 0 && " 送りを入れた人は、退勤のときに送り件数を聞きます。"}
            </p>
            {setup?.wage_next && (
              <p className="text-sm" style={{ color: "var(--color-accent)" }}>
                {fmtDate(setup.wage_next.effective_from)} から {yen(setup.wage_next.hourly_wage)} に変わる予定です。
              </p>
            )}
            {employee && curWage && <WageHistory employeeId={employee.id} />}
          </section>
        )}

        {showPay && (
          <section className="card-2 space-y-2" data-testid="setup-pay">
            <div className="font-semibold">
              支払い方
              {!canPayEdit && <span className="badge badge-warn ml-2">見るだけ</span>}
            </div>
            <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
              {methods.map((m) => (
                <button
                  key={m.value}
                  type="button"
                  className={`btn ${method === m.value ? "btn-primary" : ""}`}
                  aria-pressed={method === m.value}
                  disabled={!canPayEdit || busy}
                  onClick={() => setMethod(m.value)}
                >
                  {m.label}
                </button>
              ))}
            </div>
            {methodHint && (
              <p className="text-sm" style={muted}>
                {methodHint}
              </p>
            )}
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {method === "mixed" && (
                <Field label="1日に渡す額（円）" hint={mixedMissing ? "1日に渡す額を入れてください" : "その日の報酬がこの額より少ない日は、全額を渡します。"}>
                  <input
                    className="input num"
                    inputMode="numeric"
                    placeholder="10000"
                    value={dailyAmount}
                    disabled={!canPayEdit || busy}
                    onChange={(e) => setDailyAmount(e.target.value.replace(/[^\d]/g, ""))}
                    aria-label="1日に渡す額（円）"
                  />
                </Field>
              )}
              <Field label="契約の種類">
                <select className="input" value={contractType} disabled={!canPayEdit || busy} onChange={(e) => setContractType(e.target.value)} aria-label="契約の種類">
                  {CONTRACT_TYPES.map((t) => (
                    <option key={t.value} value={t.value}>
                      {t.label}
                    </option>
                  ))}
                </select>
              </Field>
            </div>
            <p className="text-sm" style={muted}>
              {employee && !setup?.pay?.contract_id && "いまは契約の登録がなく、日払いの扱いです。変えて保存すると、契約もここで一緒に登録されます。"}
              {employee && setup?.pay?.contract_id && contractType !== curType && "契約の種類を変えると、税務区分の確認はやり直しになります。"}
              {" "}税務区分の確認・契約書・控除は「キャスト契約・税務区分」の画面で行います。
            </p>
          </section>
        )}

        {showYobi && yobi && (
          <section className="card-2 space-y-1" data-testid="yobi-back-field">
            <Field label={`${yobiName}バック（${yobiName}のある会計の何%か・この店舗）`} hint={yobiTooBig ? "100% 以下にしてください" : undefined}>
              <span className="flex items-center gap-2">
                <span>会計の</span>
                <input
                  className="input num"
                  style={{ maxWidth: 140 }}
                  inputMode="decimal"
                  value={yobiValue}
                  placeholder="なし"
                  disabled={!yobi.canEdit || busy || !yobiLoaded}
                  onChange={(e) => setYobiInput(e.target.value.replace(/[^\d.]/g, ""))}
                  aria-label={`${yobiName}バック（%）`}
                />
                <span>%</span>
                {!yobi.canEdit && <span className="badge badge-warn">見るだけ（変更はオーナー）</span>}
              </span>
            </Field>
            {mine.error ? (
              <ErrorBox error={mine.error} onRetry={() => mine.reload(false)} />
            ) : (
              <p className="text-sm" style={muted}>
                {yobiStoreText(yobiName, yobi.unit, yobi.bill)} 保存した営業日から使われ、それより前の会計は変わりません。
              </p>
            )}
            {mineRow?.calc_type === "fixed" && (
              <p className="text-sm" style={{ color: "var(--color-warn)" }}>
                いまは 1 会計 {yen(mineRow.value)}（バック設定（詳しく）で登録）です。% を入れると置き換わります。
              </p>
            )}
          </section>
        )}

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <div className="space-y-2">
            <Toggle checked={form.is_active} onChange={(v) => setForm({ ...form, is_active: v })} label="在籍中" />
            {employee && <Toggle checked={form.assigned} onChange={(v) => setForm({ ...form, assigned: v })} label="この店舗に配属" />}
          </div>
          <Field label="退職日">
            <input type="date" className="input" value={form.left_on} onChange={(e) => setForm({ ...form, left_on: e.target.value })} />
          </Field>
          <div className="md:col-span-2">
            <Field label="メモ">
              <textarea className="input" value={form.note} onChange={(e) => setForm({ ...form, note: e.target.value })} />
            </Field>
          </div>
        </div>
      </div>
      {employee && !form.is_active && (
        <p className="text-sm mt-2" style={{ color: "var(--color-warn)" }}>
          在籍をOFFにすると、ログインは無効化され全店舗の配属が停止されます。過去の売上・勤怠・支払履歴は残ります。
        </p>
      )}
    </Modal>
  );
}

function LoginModal({ employee, onClose, onSaved, setSave }: { employee: Employee; onClose: () => void; onSaved: () => Promise<void>; setSave: (s: SaveState) => void }) {
  const [username, setUsername] = useState(employee.user_username ?? "");
  const [password, setPassword] = useState("");
  const [enabled, setEnabled] = useState(employee.user_username ? employee.login_enabled : true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  return (
    <Modal
      title={`${employee.display_name} のログインアカウント`}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            キャンセル
          </button>
          <button
            className="btn btn-primary"
            disabled={busy || (!employee.user_username && (!username || !password))}
            onClick={async () => {
              setBusy(true);
              setErr(null);
              setSave({ kind: "saving" });
              try {
                await api(`/api/staff/employees/${employee.id}/login-account`, { method: "POST", body: { username, password, enabled } });
                setSave({ kind: "saved" });
                await onSaved();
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
      <ErrorBox error={err} />
      <p className="text-sm mb-3" style={{ color: "var(--color-muted)" }}>
        ログイン権限は配属店舗の役割（{employee.assignments.filter((a) => a.is_active).map((a) => `${a.store_name}: ${EMPLOYEE_ROLE_LABELS[a.role] ?? a.role}`).join("、") || "配属なし"}）に従います。
        {employee.assignments.some((a) => a.is_active && isOwnerRole(a.role)) && " 役割がオーナーの店舗では、店舗管理者と同じ権限になります。"}
      </p>
      <div className="space-y-3">
        <Field label="ユーザー名">
          <input className="input" value={username} onChange={(e) => setUsername(e.target.value)} disabled={!!employee.user_username} autoCapitalize="none" />
        </Field>
        <Field label={employee.user_username ? "新しいパスワード（変更する場合のみ）" : "パスワード（8文字以上）"}>
          <input className="input" type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="new-password" />
        </Field>
        <Toggle checked={enabled} onChange={setEnabled} label="ログインを許可" />
      </div>
    </Modal>
  );
}

function WageModal({ employee, onClose, canEdit, setSave }: { employee: Employee; onClose: () => void; canEdit: boolean; setSave: (s: SaveState) => void }) {
  const [data, setData] = useState<Wages | null>(null);
  const [err, setErr] = useState<unknown>(null);
  const [wage, setWage] = useState("");
  const [send, setSend] = useState("");
  const [from, setFrom] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState(false);

  if (!loaded) {
    setLoaded(true);
    api<Wages>(`/api/staff/employees/${employee.id}/wages`)
      .then(setData)
      .catch(setErr);
  }

  return (
    <Modal title={`${employee.display_name} の時給（この店舗）`} onClose={onClose}>
      <ErrorBox error={err} />
      {!data && !err && <Spinner />}
      {data && (
        <div className="space-y-3">
          <div className="card-2">
            現在の時給: <span className="text-2xl font-bold num">{data.current ? yen(data.current) : "未設定"}</span>
            {data.current_send && (
              <span className="ml-4">
                送り 1件: <span className="text-2xl font-bold num">{yen(data.current_send)}</span>
              </span>
            )}
          </div>
          <table className="table num">
            <thead>
              <tr>
                <th>適用開始日</th>
                <th>時給</th>
                <th>送り 1件</th>
                <th>メモ</th>
                <th>登録者</th>
              </tr>
            </thead>
            <tbody>
              {data.history.map((h) => (
                <tr key={h.id}>
                  <td>{fmtDate(h.effective_from)}</td>
                  <td>{yen(h.hourly_wage)}</td>
                  <td>{Number(h.per_send_amount) > 0 ? yen(h.per_send_amount) : "—"}</td>
                  <td>{h.note}</td>
                  <td>{h.created_by_name}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {canEdit && (
            <div className="card-2 space-y-2">
              <div className="font-semibold">時給を変更（履歴として追加。過去の確定済み集計は変わりません）</div>
              <div className="grid grid-cols-2 gap-2">
                <Field label="時給（円）">
                  <input className="input" inputMode="numeric" value={wage} onChange={(e) => setWage(e.target.value.replace(/[^\d]/g, ""))} />
                </Field>
                <Field label="送り 1件（円・ドライバーだけ）" hint="入れた人は、退勤のときに送り件数を聞きます。報酬 = 時給×勤務時間 ＋ 送り件数×この額。">
                  <input className="input" inputMode="numeric" placeholder="0" value={send} onChange={(e) => setSend(e.target.value.replace(/[^\d]/g, ""))} />
                </Field>
                <Field label="適用開始日">
                  <input type="date" className="input" value={from} onChange={(e) => setFrom(e.target.value)} />
                </Field>
              </div>
              <Field label="メモ">
                <input className="input" value={note} onChange={(e) => setNote(e.target.value)} />
              </Field>
              <button
                className="btn btn-primary"
                disabled={busy || !wage || !from}
                onClick={async () => {
                  setBusy(true);
                  setSave({ kind: "saving" });
                  try {
                    await api(`/api/staff/employees/${employee.id}/wages`, { method: "POST", body: { hourly_wage: wage, per_send_amount: send || "0", effective_from: from, note } });
                    const d = await api<Wages>(`/api/staff/employees/${employee.id}/wages`);
                    setData(d);
                    setWage("");
                    setSend("");
                    setSave({ kind: "saved" });
                  } catch (e) {
                    setErr(e);
                    setSave({ kind: "error", error: e });
                  } finally {
                    setBusy(false);
                  }
                }}
              >
                追加する
              </button>
            </div>
          )}
        </div>
      )}
    </Modal>
  );
}
