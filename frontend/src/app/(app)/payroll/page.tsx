"use client";

import { useEffect, useRef, useState } from "react";
import { DailyPayoutBoard, SendCountModal } from "@/components/DailyPayouts";
import { DateRangeBar, useDateRange } from "@/components/DateRange";
import { ShiftTimeDialog, ShiftVoidDialog, type TimeMeta } from "@/components/ShiftTimeDialog";
import { TabletLock } from "@/components/TabletLock";
import { useToast } from "@/components/Toast";
import { Empty, ErrorBox, Field, Modal, PageHeader, SaveStatus, Spinner, Stat, type SaveState } from "@/components/ui";
import { api, ApiError, downloadFile, errorMessage, newIdempotencyKey } from "@/lib/api";
import { fmtId } from "@/components/ReportKit";
import { addDays, fmtDate, fmtDateTime, fmtMinutes, fmtTime, fmtWorked, isOwnerRole, monthStart, todayJst, toInt, yen } from "@/lib/format";
import { useSession } from "@/lib/session";
import { useTabletMenu } from "@/lib/tablet";
import type { DailyPayout, Employee, PayoutDeductionOption, PayoutDeductionRow } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";

type Shift = {
  id: number;
  employee: number;
  employee_name: string;
  business_date: string;
  clock_in: string;
  clock_out: string | null;
  /** ドライバーの送り件数 */
  send_count: number;
  /** 送り 1 件の額（その営業日に有効な設定）。null = 送りの報酬がない人 */
  send_rate: string | null;
  note: string;
  breaks: { id: number; started_at: string; ended_at: string | null }[];
  corrections: { id: number; reason: string; corrected_by_name: string; corrected_at: string }[];
  worked_minutes: number;
};
/** 時給の計算に使った時間が記録した勤務時間と違うときの小さい表示 */
function payTimeSub(s: { worked_minutes: number; pay_minutes?: number }): string | undefined {
  return s.pay_minutes !== undefined && s.pay_minutes !== s.worked_minutes ? `時給の計算は ${fmtMinutes(s.pay_minutes)}` : undefined;
}

type ShiftsRes = { from: string; to: string; shifts: Shift[]; open_shifts: Shift[] };
type BackEntry = { id: number; employee_name: string; visit_slip_number: number | null; visit_public_id: string | null; line_name: string | null; kind: string; business_date: string; amount: string; status: string; status_label: string; reason: string };
type Statement = {
  employee_id: number;
  employee_name: string;
  start_date: string;
  end_date: string;
  worked_minutes: number;
  /** 時給の計算に使った勤務時間（集計し直した分だけ返る。保存済みの締めには無い） */
  pay_minutes?: number;
  wage_amount: string;
  back_amount: string;
  gross_amount: string;
  paid_amount: string;
  withheld_amount: string;
  deducted_amount: string;
  balance_amount: string;
  payment_method: string;
  payment_method_label: string;
  /** daily_custom: その日に額を決める日払い（店舗設定）。残額がたまり、月末に締めて翌月に渡す */
  pay_plan: "daily" | "daily_settlement" | "daily_custom" | "monthly";
  /** 月払い（月末締めで渡す人） */
  monthly: boolean;
  daily_fixed_amount: string | null;
  missing_wage_setting: boolean;
  worked_days: number;
  send_count: number;
  send_amount: string;
  shifts: { shift_id: number; business_date: string; minutes: number; hourly_wage: string | null; amount: string; open: boolean; send_count: number; send_amount: string }[];
  notice: string;
};
/** 支払集計の日ごとの内訳（/api/staff/statements/days）。金額はサーバーの計算をそのまま出す */
type StatementDays = {
  statement: Statement;
  days: {
    date: string;
    worked_minutes: number;
    wage_amount: string;
    send_count: number;
    send_amount: string;
    back_amount: string;
    /** その日の報酬（時給分＋送り＋確定バック） */
    gross_amount: string;
    /** 期間の初日からの報酬の累計 */
    cumulative_gross: string;
    paid_amount: string;
    withheld_amount: string;
    deducted_amount: string;
    /** その日までの残り（累計 − 渡した額 − 源泉 − 控除） */
    balance_amount: string;
    payments: { id: number; kind: string; kind_label: string; method: string; amount: string; withholding_amount: string; deduction_amount: string; paid_on: string; paid_at: string; note: string }[];
  }[];
};
/** 締め払いのプレビュー（/api/staff/settlements） */
type SettlementPreview = {
  statement: Statement;
  remaining_gross: string;
  deductions: PayoutDeductionRow[];
  deduction_options: PayoutDeductionOption[];
  other_deduction_amount: string;
  withholding_enabled: boolean;
  category: string;
  withholding_status: string;
  withholding_amount: string;
  reasons: string[];
  net_amount: string;
};
type MyData = {
  employee: Employee | null;
  message?: string;
  from: string;
  to: string;
  open_shift: Shift | null;
  shifts: Shift[];
  backs: BackEntry[];
  back_total_confirmed: string;
  statement?: Statement;
  today_payout?: DailyPayout;
};
type PayPeriod = { id: number; start_date: string; end_date: string; pay_date: string | null; status: string; closed_at: string | null; note: string; statements: { id: number; employee_name: string; worked_minutes: number; wage_amount: string; back_amount: string; gross_amount: string; paid_amount: string; balance_amount: string }[] };

/** 支払集計・バック集計の「名前だけの一覧」（?view=names）。金額は入っていない */
type StatementName = { employee_id: number; employee_name: string; has_balance: boolean };
type BackPeople = { from: string; to: string; people: { employee_id: number; employee_name: string }[] };
type BackList = { summary: { employee_id: number; employee_name: string; confirmed: string; pending: string; count: number }[]; entries: BackEntry[] };

/**
 * 給与・支払い（メニューの「管理」）。
 * 金額の出る画面はここにまとめる: 本日のお渡し（日払い・精算書）／バック集計／支払集計・締め払い。
 * 出勤・退勤を押すだけの画面（金額なし）は /attendance。
 *
 * 開いた時点では名前だけを出す（ほかの人の給与・時給・バックが見えないように、金額はサーバーからも読み込まない）。
 * 名前を押した 1 人だけ明細を読んで出す。一度に開くのは 1 人。
 * ほかの画面・タブへ移ると、その部品ごと外れるので、開いていた明細は必ず閉じた状態に戻る。
 */
export default function PayrollPage() {
  const { can, me, store } = useSession();
  const tabletMenu = useTabletMenu();
  // 鍵付きの画面を開ける会社のタブレット: 表で許可していない「バック集計」「支払集計・締め払い」を暗証番号で開く（この画面にいるあいだだけ）
  const [askPin, setAskPin] = useState(false);
  const manage = can("attendance.manage");
  const canPayout = can("payroll.pay") && manage;
  const tabs: { key: Tab; label: string; show: boolean }[] = [
    { key: "today", label: "本日のお渡し", show: canPayout },
    { key: "backs", label: "バック集計", show: can("backs.view_all") },
    { key: "pay", label: "支払集計・締め払い", show: can("payroll.view_all") },
    { key: "all", label: "勤怠の一覧", show: manage },
    { key: "me", label: "自分の勤怠・成績", show: !!me?.employee },
  ];
  const visible = tabs.filter((t) => t.show);
  const [picked, setTab] = useState<Tab | null>(null);
  const tab = visible.find((t) => t.key === picked)?.key ?? visible[0]?.key ?? null;
  const [save, setSave] = useState<SaveState>({ kind: "idle" });
  return (
    <div className="space-y-4">
      <PageHeader
        title="給与・支払い"
        subtitle={
          tab === "today"
            ? "名前を押すと、その人の明細とお渡し額（時給×勤務時間＋その日の確定バック）が出ます。手渡ししたら「渡した」を押してください。精算書もここから出せます。"
            : tab === "backs" || tab === "pay"
              ? "名前を押すと、その人の明細が出ます。勤務時間×時給・送り（ドライバー）・確定バックに基づく支払集計です。所得税・社会保険・割増賃金などの法定控除は含みません（正式な給与計算ではありません）。"
              : "勤務時間×時給・送り（ドライバー）・確定バックに基づく支払集計です。所得税・社会保険・割増賃金などの法定控除は含みません（正式な給与計算ではありません）。"
        }
        actions={
          <>
            <SaveStatus state={save} />
            {visible.map((t) => (
              <button key={t.key} className={`btn ${t.key === "today" ? "btn-lg" : "btn-sm"} ${tab === t.key ? "btn-primary" : ""}`} onClick={() => setTab(t.key)}>
                {t.label}
              </button>
            ))}
          </>
        }
      />
      {visible.length === 0 && <div className="card">この画面を見る権限がありません。</div>}
      {store?.is_tablet && !can("payroll.view_all") && tabletMenu.unlockable && (
        askPin ? (
          <TabletLock compact screen="/payroll" label="バック集計・支払集計・締め払い" />
        ) : (
          <button className="btn" onClick={() => setAskPin(true)}>
            🔒 バック集計・支払集計・締め払いを開く（暗証番号）
          </button>
        )
      )}
      {store?.is_tablet && !can("payroll.view_all") && !tabletMenu.unlockable && (
        <p className="text-sm" style={{ color: "var(--color-muted)" }}>
          「支払集計・締め払い」は、パソコンの「店舗設定 → 権限」でタブレットに「全員の支払集計・締め払い」を許可すると、ここに出ます。
        </p>
      )}
      {tab === "today" && <DailyPayoutBoard namesOnly />}
      {tab === "me" && <MyTab setSave={setSave} />}
      {tab === "all" && <AllShiftsTab />}
      {tab === "backs" && <BacksTab />}
      {tab === "pay" && <PayTab setSave={setSave} />}
    </div>
  );
}

type Tab = "today" | "me" | "all" | "backs" | "pay";

/**
 * 名前だけの一覧。押した 1 人のところにだけ明細（children）を開く（一度に開くのは 1 人。開いた人は横いっぱいに広げる）。
 * 明細の中身は、押した人の分だけを呼び出し側が読み込む。
 */
function PersonList<P extends { employee_id: number; employee_name: string }>({
  people,
  openId,
  onToggle,
  badge,
  children,
}: {
  people: P[];
  openId: number | null;
  onToggle: (id: number | null) => void;
  badge?: (p: P) => React.ReactNode;
  children: (p: P) => React.ReactNode;
}) {
  return (
    <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-2 items-start">
      {people.map((p) => {
        const open = openId === p.employee_id;
        return (
          <div key={p.employee_id} className={`card ${open ? "md:col-span-2 xl:col-span-3" : ""}`} style={open ? { borderColor: "var(--color-accent)", borderWidth: 2 } : undefined}>
            <button
              type="button"
              className="flex items-center justify-between gap-2 w-full text-left"
              style={{ minHeight: 56 }}
              onClick={() => onToggle(open ? null : p.employee_id)}
              aria-expanded={open}
            >
              <span className="text-2xl font-bold">{p.employee_name}</span>
              <span className="flex items-center gap-2 shrink-0">
                {badge?.(p)}
                <span className="text-sm" style={{ color: "var(--color-muted)" }}>
                  {open ? "閉じる ▲" : "▼"}
                </span>
              </span>
            </button>
            {open && <div className="mt-3 space-y-3">{children(p)}</div>}
          </div>
        );
      })}
    </div>
  );
}

function ClockButtons({ shift, employeeId, employeeName, onDone, setSave }: { shift: Shift | null; employeeId: number | "me"; employeeName?: string; onDone: () => Promise<void>; setSave: (s: SaveState) => void }) {
  const [busy, setBusy] = useState(false);
  // ドライバー（送り 1 件の額がある人）は退勤のときに送り件数を聞く
  const [asking, setAsking] = useState(false);
  const onBreak = shift?.breaks.some((b) => !b.ended_at);
  async function run(path: string, body: unknown, label: string) {
    setBusy(true);
    setSave({ kind: "saving", label });
    try {
      await api(path, { method: "POST", idempotencyKey: newIdempotencyKey(), body });
      setSave({ kind: "saved" });
      await onDone();
    } catch (e) {
      setSave({ kind: "error", error: e });
    } finally {
      setBusy(false);
    }
  }
  if (!shift)
    return (
      <button className="btn btn-ok btn-lg" disabled={busy} onClick={() => run("/api/staff/shifts/clock-in", { employee_id: employeeId }, "出勤を記録中…")}>
        出勤
      </button>
    );
  return (
    <div className="flex flex-wrap gap-2">
      <button className="btn btn-lg" disabled={busy} onClick={() => run(`/api/staff/shifts/${shift.id}/break`, { action: onBreak ? "end" : "start" }, "休憩を記録中…")}>
        {onBreak ? "休憩終了" : "休憩開始"}
      </button>
      <button
        className="btn btn-danger btn-lg"
        disabled={busy}
        onClick={() => (shift.send_rate ? setAsking(true) : run(`/api/staff/shifts/${shift.id}/clock-out`, {}, "退勤を記録中…"))}
      >
        退勤
      </button>
      {asking && (
        <SendCountModal
          row={{ employee_name: employeeName ?? shift.employee_name, send_rate: shift.send_rate }}
          onClose={() => setAsking(false)}
          onConfirm={async (n) => {
            setAsking(false);
            await run(`/api/staff/shifts/${shift.id}/clock-out`, { send_count: n }, "退勤を記録中…");
          }}
        />
      )}
    </div>
  );
}

function MyTab({ setSave }: { setSave: (s: SaveState) => void }) {
  const [range, setRange, bd] = useDateRange();
  const from = range?.from ?? "";
  const to = range?.to ?? "";
  const q = useLoad<MyData>(range ? `/api/staff/me?from=${from}&to=${to}` : null);
  if (q.error) return <ErrorBox error={q.error} onRetry={() => q.reload(false)} />;
  // 営業日の取得 → 自分のデータの取得、の順に読み込むので、揃うまでは読み込み中を出す
  if (!range || q.loading || !q.data) return <Spinner />;
  const d = q.data;
  if (!d.employee) return <div className="card">{d.message ?? "従業員情報がありません。"}</div>;
  return (
    <div className="space-y-4">
      <div className="card flex flex-wrap items-center gap-4">
        <div>
          <div className="font-bold text-lg">{d.employee.display_name}</div>
          {d.open_shift ? (
            <div className="text-sm" style={{ color: "var(--color-ok)" }}>
              出勤中（{fmtTime(d.open_shift.clock_in)} から・{fmtMinutes(d.open_shift.worked_minutes)}）{d.open_shift.breaks.some((b) => !b.ended_at) && " ・ 休憩中"}
            </div>
          ) : isOwnerRole(d.employee.this_store_role) ? (
            <div className="text-sm" style={{ color: "var(--color-muted)" }}>
              役割がオーナーのため、出勤・退勤は記録しません
            </div>
          ) : (
            <div className="text-sm" style={{ color: "var(--color-muted)" }}>
              退勤中
            </div>
          )}
        </div>
        {/* 役割がオーナーの人は出勤を押さない（役割を変える前の勤務が出勤のままなら、退勤だけ押せる） */}
        {(d.open_shift || !isOwnerRole(d.employee.this_store_role)) && (
          <div className="ml-auto">
            <ClockButtons shift={d.open_shift} employeeId="me" onDone={() => q.reload()} setSave={setSave} />
          </div>
        )}
      </div>
      <div className="flex items-center gap-2">
        <DateRangeBar range={range} onChange={setRange} businessDate={bd} />
      </div>
      {d.today_payout && d.today_payout.status !== "absent" && (
        <div
          className="card flex flex-wrap items-center gap-4"
          style={{ borderColor: d.today_payout.status === "paid" ? "var(--color-ok)" : d.today_payout.pay_plan === "daily_custom" ? "var(--color-accent)" : "var(--color-warn)" }}
        >
          <div>
            <div className="text-lg">
              {d.today_payout.pay_plan === "monthly"
                ? "本日の報酬（月払い・月末締めで受け取り）"
                : d.today_payout.pay_plan === "daily_custom"
                  ? "本日の報酬（日払いは受け取るときに額を決めます・残りは月末締め）"
                  : "本日のお渡し"}
              {d.today_payout.working && "（退勤したら確定）"}
            </div>
            <div className="text-sm num" style={{ color: "var(--color-muted)" }}>
              勤務 {fmtWorked(d.today_payout.worked_minutes, d.today_payout.pay_minutes)} {yen(d.today_payout.wage_amount)}
              {d.today_payout.send_count > 0 && ` ＋ 送り ${d.today_payout.send_count}件 ${yen(d.today_payout.send_amount)}`} ＋ バック {yen(d.today_payout.back_confirmed)}
              {toInt(d.today_payout.addition_amount) > 0 && ` ＋ プラス ${yen(d.today_payout.addition_amount)}`}
            </div>
          </div>
          <div className="ml-auto text-right">
            <div className="text-4xl font-bold num">{yen(d.today_payout.gross_amount)}</div>
            <div className="text-lg font-bold" style={{ color: d.today_payout.status === "paid" ? "var(--color-ok)" : "var(--color-warn)" }}>
              {d.today_payout.status === "paid"
                ? "✓ 受け取り済み"
                : toInt(d.today_payout.paid_amount) > 0
                  ? `受け取り済み ${yen(d.today_payout.paid_amount)}`
                  : d.today_payout.working
                    ? "勤務中"
                    : d.today_payout.status === "monthly"
                      ? "月末締めで受け取り"
                      : d.today_payout.pay_plan === "daily_custom"
                        ? "本日は未受け取り"
                        : "未受け取り"}
            </div>
            {d.today_payout.month && (
              <div className="text-base num" style={{ color: "var(--color-muted)" }}>
                今月の累計 {yen(d.today_payout.month.gross_amount)} ・ 受け取った額 {yen(d.today_payout.month.paid_amount)} ・ 残り {yen(d.today_payout.month.available_amount)}
              </div>
            )}
          </div>
        </div>
      )}
      {d.statement && (
        <div className="grid grid-cols-2 md:grid-cols-5 gap-2">
          <Stat label="勤務時間" value={fmtMinutes(d.statement.worked_minutes)} sub={payTimeSub(d.statement)} />
          <Stat label="時給分" value={yen(d.statement.wage_amount)} sub={d.statement.missing_wage_setting ? "時給未設定の勤務あり" : undefined} accent={d.statement.missing_wage_setting ? "warn" : undefined} />
          <Stat label="確定バック" value={yen(d.statement.back_amount)} sub={d.statement.send_count > 0 ? `送り ${d.statement.send_count}件 ${yen(d.statement.send_amount)}` : undefined} />
          <Stat label="支給対象額" value={yen(d.statement.gross_amount)} />
          <Stat label="支払済 / 残額" value={`${yen(d.statement.paid_amount)} / ${yen(d.statement.balance_amount)}`} />
        </div>
      )}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <div className="card">
          <h2 className="font-bold mb-2">勤怠</h2>
          <ShiftTable shifts={d.shifts} />
        </div>
        <div className="card">
          <h2 className="font-bold mb-2">バック（確定 {yen(d.back_total_confirmed)}）</h2>
          <BackTable backs={d.backs} />
        </div>
      </div>
    </div>
  );
}

function ShiftTable({ shifts, onCorrect, onVoid }: { shifts: Shift[]; onCorrect?: (s: Shift) => void; onVoid?: (s: Shift) => void }) {
  if (shifts.length === 0) return <Empty>勤怠はありません</Empty>;
  return (
    <div className="scroll-x">
      <table className="table num">
        <thead>
          <tr>
            <th>営業日</th>
            <th>従業員</th>
            <th>出勤</th>
            <th>退勤</th>
            <th>休憩</th>
            <th>勤務</th>
            <th>送り</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          {shifts.map((s) => (
            <tr key={s.id}>
              <td>{fmtDate(s.business_date)}</td>
              <td>{s.employee_name}</td>
              <td>{fmtDateTime(s.clock_in)}</td>
              <td>{s.clock_out ? fmtDateTime(s.clock_out) : <span className="badge badge-ok">勤務中</span>}</td>
              <td>{s.breaks.length ? s.breaks.map((b) => `${fmtTime(b.started_at)}-${b.ended_at ? fmtTime(b.ended_at) : "…"}`).join(", ") : "—"}</td>
              <td>
                {fmtMinutes(s.worked_minutes)}
                {s.corrections.length > 0 && <span className="badge ml-1" title={s.corrections.map((c) => c.reason).join(" / ")}>修正{s.corrections.length}</span>}
              </td>
              <td>{s.send_rate || s.send_count > 0 ? `${s.send_count}件` : "—"}</td>
              <td className="whitespace-nowrap">
                {onCorrect && (
                  <button className="btn btn-sm" onClick={() => onCorrect(s)}>
                    修正
                  </button>
                )}{" "}
                {onVoid && (
                  <button className="btn btn-sm" style={{ color: "var(--color-danger)" }} onClick={() => onVoid(s)}>
                    取消
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function BackTable({ backs }: { backs: BackEntry[] }) {
  if (backs.length === 0) return <Empty>バックはありません</Empty>;
  return (
    <div className="scroll-x">
      <table className="table num">
        <thead>
          <tr>
            <th>営業日</th>
            <th>従業員</th>
            <th>内容</th>
            <th>金額</th>
            <th>状態</th>
          </tr>
        </thead>
        <tbody>
          {backs.map((b) => (
            <tr key={b.id} style={{ opacity: b.status === "reversed" ? 0.5 : 1 }}>
              <td>{fmtDate(b.business_date)}</td>
              <td>{b.employee_name}</td>
              <td>
                {b.visit_public_id ? `伝票 ${fmtId(b.visit_public_id)} ` : ""}
                {b.line_name ?? (b.kind === "adjustment" ? "調整" : b.kind)}
                {b.reason && <span className="text-xs ml-1" style={{ color: "var(--color-muted)" }}>({b.reason})</span>}
              </td>
              <td style={{ color: Number(b.amount) < 0 ? "var(--color-danger)" : undefined }}>{yen(b.amount)}</td>
              <td>
                <span className={`badge ${b.status === "confirmed" ? "badge-ok" : b.status === "pending" ? "badge-warn" : "badge-danger"}`}>{b.status_label}</span>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function AllShiftsTab() {
  const { can } = useSession();
  const toast = useToast();
  const [range, setRange, bd] = useDateRange();
  const from = range?.from ?? "";
  const to = range?.to ?? "";
  const q = useLoad<ShiftsRes>(range ? `/api/staff/shifts?from=${from}&to=${to}` : null);
  const employees = useLoad<Employee[]>("/api/staff/employees?active=1");
  const meta = useLoad<TimeMeta>("/api/staff/attendance-board?rows=0", [], { refetchOnFocus: false });
  const [correct, setCorrect] = useState<Shift | null>(null);
  const [voiding, setVoiding] = useState<Shift | null>(null);
  const [manual, setManual] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <DateRangeBar range={range} onChange={setRange} businessDate={bd} />
        <button className="btn btn-sm" onClick={() => setManual(true)} disabled={!meta.data}>
          ＋ 押し忘れを登録
        </button>
        {can("export.attendance") && (
          <button className="btn btn-sm" onClick={() => downloadFile(`/api/exports/attendance.csv?from=${from}&to=${to}`).catch(setErr)}>
            勤怠CSV
          </button>
        )}
      </div>
      <p className="text-sm" style={{ color: "var(--color-muted)" }}>
        出勤・退勤のボタンは、メニューの「出勤・退勤」の画面にあります（そちらでも、日付を戻して時刻・送り件数を直せます）。間違えて押した出勤は「取消」で消せます（時刻が違うだけなら「修正」）。
      </p>
      <ErrorBox error={q.error || err || meta.error} />
      <div className="card">{q.loading ? <Spinner /> : <ShiftTable shifts={q.data?.shifts ?? []} onCorrect={setCorrect} onVoid={setVoiding} />}</div>
      {correct && (
        <ShiftTimeDialog
          target={{ kind: "edit", shiftId: correct.id, employeeName: correct.employee_name }}
          meta={meta.data ?? undefined}
          onClose={() => setCorrect(null)}
          onSaved={async () => {
            setCorrect(null);
            await q.reload();
            toast.show({ message: `${correct.employee_name}さんの勤怠を直しました` });
          }}
          onVoided={async (v) => {
            setCorrect(null);
            await q.reload();
            toast.show({ message: `${v.employee_name}さんの勤怠を取り消しました`, tone: "info" });
          }}
        />
      )}
      {voiding && (
        <ShiftVoidDialog
          shiftId={voiding.id}
          employeeName={voiding.employee_name}
          meta={meta.data ?? undefined}
          onClose={() => setVoiding(null)}
          onVoided={async (v) => {
            setVoiding(null);
            await q.reload();
            toast.show({ message: `${v.employee_name}さんの勤怠を取り消しました`, tone: "info" });
          }}
        />
      )}
      {manual && meta.data && (
        <ShiftTimeDialog
          target={{ kind: "add", date: range && range.to < meta.data.now_date ? range.to : meta.data.now_date, employees: employees.data ?? [], askSends: true }}
          meta={meta.data}
          onClose={() => setManual(false)}
          onSaved={async () => {
            setManual(false);
            await q.reload();
            toast.show({ message: "勤務を登録しました" });
          }}
        />
      )}
    </div>
  );
}

function BacksTab() {
  const { can } = useSession();
  const [range, setRange, bd] = useDateRange();
  const from = range?.from ?? "";
  const to = range?.to ?? "";
  // 開いた時点では、期間にバックがある人の名前だけ（金額は読み込まない）。名前を押した 1 人の分だけ読む
  const q = useLoad<BackPeople>(range ? `/api/staff/backs?view=names&from=${from}&to=${to}` : null);
  const [openId, setOpenId] = useState<number | null>(null);
  const one = useLoad<BackList>(range && openId !== null ? `/api/staff/backs?from=${from}&to=${to}&employee=${openId}` : null);
  const [err, setErr] = useState<unknown>(null);
  // 期間を変えたら、開いていた明細を閉じる
  useEffect(() => {
    setOpenId(null);
  }, [from, to]);
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <DateRangeBar range={range} onChange={setRange} businessDate={bd} />
        {can("export.backs") && (
          <button className="btn btn-sm" onClick={() => downloadFile(`/api/exports/backs.csv?from=${from}&to=${to}`).catch(setErr)}>
            バックCSV
          </button>
        )}
      </div>
      <ErrorBox error={q.error || err} onRetry={() => q.reload(false)} />
      {q.loading && <Spinner />}
      {q.data && q.data.people.length === 0 && <Empty>この期間のバックはありません</Empty>}
      {q.data && (
        <PersonList people={q.data.people} openId={openId} onToggle={setOpenId}>
          {(p) => {
            const s = one.data?.summary.find((x) => x.employee_id === p.employee_id);
            if (one.error) return <ErrorBox error={one.error} onRetry={() => one.reload(false)} />;
            // 別の人に開き直した直後は、前の人の分が残っているあいだ読み込み中にする（前の人の金額を出さない）
            if (one.loading || !one.data || (one.data.summary.length > 0 && !s)) return <Spinner label="明細を読み込み中…" />;
            return (
              <>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                  <Stat label="確定バック" value={yen(s?.confirmed ?? 0)} />
                  <Stat label="未確定" value={yen(s?.pending ?? 0)} sub={`${s?.count ?? 0}件`} />
                </div>
                <BackTable backs={one.data.entries} />
              </>
            );
          }}
        </PersonList>
      )}
    </div>
  );
}

function PayTab({ setSave }: { setSave: (s: SaveState) => void }) {
  const { can } = useSession();
  const [range, setRange, bd] = useDateRange();
  const from = range?.from ?? "";
  const to = range?.to ?? "";
  // 開いた時点では名前と「残額があるか」だけ（金額は読み込まない）。名前を押した 1 人の分だけ読む
  const [people, setPeople] = useState<StatementName[] | null>(null);
  const [openId, setOpenId] = useState<number | null>(null);
  const one = useLoad<Statement[]>(range && openId !== null ? `/api/staff/statements?from=${from}&to=${to}&employee=${openId}` : null);
  // 固定した明細（全員分の金額が入っている）は、下の「月ごとに明細を固定して残す」を開いたときだけ読む
  const [showPeriods, setShowPeriods] = useState(false);
  const [periods, setPeriods] = useState<PayPeriod[] | null>(null);
  const [err, setErr] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [payFor, setPayFor] = useState<Statement | null>(null);
  const [daysFor, setDaysFor] = useState<Statement | null>(null);

  // 期間を続けて切り替えたとき、前の期間の集計があとから届いて上書きしないよう、最後に頼んだ集計の結果だけを出す
  const loadSeq = useRef(0);
  async function load() {
    if (!range) return;
    const mine = ++loadSeq.current;
    setBusy(true);
    try {
      const s = await api<StatementName[]>(`/api/staff/statements?view=names&from=${from}&to=${to}`);
      const p = showPeriods ? await api<PayPeriod[]>("/api/staff/pay-periods") : null;
      if (mine !== loadSeq.current) return;
      setPeople(s);
      if (p) setPeriods(p);
      setErr(null);
    } catch (e) {
      if (mine === loadSeq.current) setErr(e);
    } finally {
      if (mine === loadSeq.current) setBusy(false);
    }
  }
  async function loadPeriods() {
    try {
      setPeriods(await api<PayPeriod[]>("/api/staff/pay-periods"));
    } catch (e) {
      setErr(e);
    }
  }
  // 期間が決まったら（初期は本日の営業日）集計する。期間を変えたら、開いていた明細を閉じる
  useEffect(() => {
    setOpenId(null);
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [range]);

  return (
    <div className="space-y-3">
      <div className="card-2 space-y-1" style={{ borderColor: "var(--color-accent)" }}>
        <p className="text-lg font-semibold">期間ごとの「支給対象額」「渡した額」「残額（締めで渡す額）」を見る画面です。</p>
        <ul className="text-base list-disc pl-5" style={{ color: "var(--color-muted)" }}>
          <li>
            <strong>日払いの人</strong>: その日に全額を渡しているので、残額はふつう 0 円です。ここでの作業はいりません。
          </li>
          <li>
            <strong>日払い＋締め払いの人</strong>: 毎日の日払い（契約で決めた 1日の額）を引いた残りが「残額」です。締めの日は、期間を締めの範囲（「今月」など）にして
            「締め払い」で残額を渡してください。残額が 0 円になります。
          </li>
          <li>
            <strong>月払いの人（月末締め）</strong>: 期間を「先月」にして、支払日に「締め払い」で渡します。店舗設定の控除（厚生費など）を差し引いた額を、レジの現金・振込などで渡せます。
            翌月に払っても先月の分として数えるので、今月の残額には入りません。
          </li>
          <li>
            <strong>その日に額を決める日払いの人</strong>（店舗設定）: その日に決めた額だけ渡すので、渡していない分が「残額」にたまります。「日ごと」を押すと、
            その日の報酬・累計・渡した額・残りが日付順に見られます。月が替わったら、期間を「先月」にして「締め払い」（レジの現金）で残額を渡してください。
          </li>
        </ul>
        <p className="text-sm" style={{ color: "var(--color-muted)" }}>
          日払いと「レジの現金」で渡した締め払いは、レジ締めの現金出金に自動で入ります。振込・レジ以外の現金はレジの計算を変えません。
          月払いの人の報酬は、経理の仕訳で月末に未払金として立て、締め払いで消します。
        </p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <DateRangeBar range={range} onChange={setRange} businessDate={bd} />
        <button
          className="btn btn-sm btn-primary"
          onClick={() => {
            load();
            one.reload();
          }}
          disabled={busy}
        >
          集計する
        </button>
        {can("export.payroll") && (
          <button className="btn btn-sm" onClick={() => downloadFile(`/api/exports/payroll.csv?from=${from}&to=${to}`).catch(setErr)}>
            支払CSV
          </button>
        )}
      </div>
      <ErrorBox error={err} />
      {busy && !people && <Spinner />}
      {people && people.length === 0 && <Empty>この店舗に配属されている従業員がいません</Empty>}
      {people && (
        <PersonList
          people={people}
          openId={openId}
          onToggle={setOpenId}
          badge={(p) => (p.has_balance ? <span className="badge badge-warn">残額あり</span> : null)}
        >
          {(p) => {
            const s = one.data?.find((x) => x.employee_id === p.employee_id);
            if (one.error) return <ErrorBox error={one.error} onRetry={() => one.reload(false)} />;
            // 別の人に開き直した直後は、前の人の分が残っているあいだ読み込み中にする（前の人の金額を出さない）
            if (one.loading || !one.data || (one.data.length > 0 && !s)) return <Spinner label="明細を読み込み中…" />;
            if (!s) return <Empty>この期間の集計はありません</Empty>;
            const balance = toInt(s.balance_amount);
            return (
              <>
                <div className="text-base" style={{ color: "var(--color-muted)" }}>
                  {s.payment_method_label} ・ {fmtDate(s.start_date)}〜{fmtDate(s.end_date)}
                </div>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
                  <Stat
                    label="勤務時間"
                    value={fmtMinutes(s.worked_minutes)}
                    sub={s.missing_wage_setting ? "時給未設定の勤務あり" : [`${s.worked_days}日`, payTimeSub(s)].filter(Boolean).join("・")}
                    accent={s.missing_wage_setting ? "warn" : undefined}
                  />
                  <Stat label="時給分" value={yen(s.wage_amount)} />
                  {s.send_count > 0 && <Stat label="送り" value={yen(s.send_amount)} sub={`${s.send_count}件`} />}
                  <Stat label="確定バック" value={yen(s.back_amount)} />
                  <Stat label="支給対象額" value={yen(s.gross_amount)} />
                  <Stat
                    label="渡した額（日払い・締め払いなど）"
                    value={yen(s.paid_amount)}
                    sub={
                      toInt(s.withheld_amount) > 0 || toInt(s.deducted_amount) > 0
                        ? `${toInt(s.withheld_amount) > 0 ? `源泉 ${yen(s.withheld_amount)} ` : ""}${toInt(s.deducted_amount) > 0 ? `控除 ${yen(s.deducted_amount)}` : ""}`
                        : undefined
                    }
                  />
                  <Stat label="残額（締めで渡す額）" value={yen(s.balance_amount)} accent={balance > 0 ? "warn" : balance < 0 ? "danger" : undefined} />
                </div>
                <div className="flex flex-wrap gap-2">
                  <button className="btn" onClick={() => setDaysFor(s)}>
                    日ごと
                  </button>
                  {can("payroll.pay") && (
                    <button className={`btn ${balance > 0 ? "btn-primary" : ""}`} onClick={() => setPayFor(s)}>
                      締め払い
                    </button>
                  )}
                </div>
                <p className="text-xs" style={{ color: "var(--color-muted)" }}>
                  {s.notice} その日のお渡し（日払い）は「本日のお渡し」の「渡した」で記録されます（レジの現金出金と関連付き、二重に数えません）。
                </p>
              </>
            );
          }}
        </PersonList>
      )}
      <details
        className="card space-y-2"
        onToggle={(e) => {
          const open = e.currentTarget.open;
          setShowPeriods(open);
          if (open && !periods) loadPeriods();
        }}
      >
        <summary className="cursor-pointer text-lg font-semibold">（任意）月ごとに明細を固定して残す</summary>
        {!periods && <Spinner />}
        {periods && (
          <>
          <p className="text-sm" style={{ color: "var(--color-muted)" }}>
            税理士への提出などで、ある期間の明細を変わらない形で残したいときだけ使います。
          </p>
          <div className="flex justify-end">
        {can("payroll.pay") && (
          <button
            className="btn btn-sm"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setSave({ kind: "saving" });
              try {
                await api("/api/staff/pay-periods", { method: "POST", body: { start_date: from, end_date: to } });
                setSave({ kind: "saved", label: "締め期間を作成しました" });
                await load();
              } catch (e) {
                setSave({ kind: "error", error: e });
              } finally {
                setBusy(false);
              }
            }}
          >
            上の期間の明細を固定する
          </button>
        )}
          </div>
          {periods.length === 0 && <Empty>締め期間はありません</Empty>}
          {periods.map((p) => (
            <details key={p.id} className="card-2">
              <summary className="cursor-pointer flex items-center gap-2">
                {fmtDate(p.start_date)} 〜 {fmtDate(p.end_date)} <span className={`badge ${p.status === "closed" ? "badge-accent" : "badge-ok"}`}>{p.status === "closed" ? "締め済" : "未締め"}</span>
                {p.status === "open" && can("payroll.pay") && (
                  <button
                    className="btn btn-sm ml-auto"
                    onClick={async (ev) => {
                      ev.preventDefault();
                      setSave({ kind: "saving", label: "締め処理中…" });
                      try {
                        await api(`/api/staff/pay-periods/${p.id}/close`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: {} });
                        setSave({ kind: "saved", label: "締めました（明細を固定）" });
                        await load();
                      } catch (e) {
                        setSave({ kind: "error", error: e });
                      }
                    }}
                  >
                    この期間を締める（明細を固定）
                  </button>
                )}
              </summary>
              {p.statements.length > 0 && (
                <table className="table num mt-2">
                  <thead>
                    <tr>
                      <th>従業員</th>
                      <th>勤務</th>
                      <th>時給分</th>
                      <th>バック</th>
                      <th>支給対象</th>
                      <th>支払済</th>
                      <th>残額</th>
                    </tr>
                  </thead>
                  <tbody>
                    {p.statements.map((s) => (
                      <tr key={s.id}>
                        <td>{s.employee_name}</td>
                        <td>{fmtMinutes(s.worked_minutes)}</td>
                        <td>{yen(s.wage_amount)}</td>
                        <td>{yen(s.back_amount)}</td>
                        <td>{yen(s.gross_amount)}</td>
                        <td>{yen(s.paid_amount)}</td>
                        <td>{yen(s.balance_amount)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </details>
          ))}
          </>
        )}
      </details>
      {daysFor && <StatementDaysModal statement={daysFor} onClose={() => setDaysFor(null)} />}
      {payFor && (
        <PaymentModal
          statement={payFor}
          businessDate={bd}
          onClose={() => setPayFor(null)}
          onSaved={async () => {
            // 渡したら明細を閉じて、名前だけの一覧に戻す（次の人に前の人の額を見せない）
            setPayFor(null);
            setOpenId(null);
            await load();
          }}
          setSave={setSave}
        />
      )}
    </div>
  );
}

const PAY_METHOD_LABELS: Record<string, string> = { cash: "レジの現金", bank: "振込", other: "現金（レジ以外）" };

/**
 * 日ごとの内訳: その日の報酬・累計・渡した額・残りを日付順に出す（その日に額を決める日払いの人の「いつ・いくら渡したか」を確かめる）。
 * 金額はサーバーの計算（/api/staff/statements/days）をそのまま出す。
 */
function StatementDaysModal({ statement, onClose }: { statement: Statement; onClose: () => void }) {
  const q = useLoad<StatementDays>(`/api/staff/statements/days?employee=${statement.employee_id}&from=${statement.start_date}&to=${statement.end_date}`);
  const st = q.data?.statement;
  return (
    <Modal
      title={`${statement.employee_name} の日ごとの内訳（${fmtDate(statement.start_date)}〜${fmtDate(statement.end_date)}）`}
      wide
      onClose={onClose}
      footer={
        <button className="btn btn-lg" onClick={onClose}>
          閉じる
        </button>
      }
    >
      <ErrorBox error={q.error} onRetry={() => q.reload(false)} />
      {q.loading && <Spinner />}
      {q.data && st && (
        <div className="space-y-3">
          <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
            <Stat label="報酬の累計" value={yen(st.gross_amount)} sub={`${st.worked_days}日・${fmtWorked(st.worked_minutes, st.pay_minutes)}`} />
            <Stat label="渡した額" value={yen(st.paid_amount)} sub={toInt(st.withheld_amount) + toInt(st.deducted_amount) > 0 ? `源泉・控除 ${yen(toInt(st.withheld_amount) + toInt(st.deducted_amount))}` : undefined} />
            <Stat label="残り" value={yen(st.balance_amount)} accent={toInt(st.balance_amount) > 0 ? "warn" : undefined} />
            <Stat label="支払方法" value={<span className="text-base">{st.payment_method_label}</span>} />
          </div>
          {q.data.days.length === 0 ? (
            <Empty>この期間の勤務・支払いはありません</Empty>
          ) : (
            <div className="scroll-x">
              <table className="table num">
                <thead>
                  <tr>
                    <th>営業日</th>
                    <th>勤務</th>
                    <th>その日の報酬</th>
                    <th>累計</th>
                    <th>渡した額</th>
                    <th>残り</th>
                  </tr>
                </thead>
                <tbody>
                  {q.data.days.map((d) => (
                    <tr key={d.date}>
                      <td>{fmtDate(d.date)}</td>
                      <td>{d.worked_minutes > 0 ? fmtMinutes(d.worked_minutes) : "—"}</td>
                      <td>
                        {yen(d.gross_amount)}
                        {toInt(d.gross_amount) !== 0 && (
                          <div className="text-xs" style={{ color: "var(--color-muted)" }}>
                            時給分 {yen(d.wage_amount)}
                            {toInt(d.send_amount) > 0 && ` ・ 送り ${d.send_count}件 ${yen(d.send_amount)}`}
                            {toInt(d.back_amount) !== 0 && ` ・ バック ${yen(d.back_amount)}`}
                          </div>
                        )}
                      </td>
                      <td>{yen(d.cumulative_gross)}</td>
                      <td>
                        {d.payments.length === 0 ? (
                          "—"
                        ) : (
                          <>
                            <span className="font-semibold">{yen(d.paid_amount)}</span>
                            {d.payments.map((p) => (
                              <div key={p.id} className="text-xs" style={{ color: "var(--color-muted)" }}>
                                {p.kind_label} {yen(p.amount)}（{PAY_METHOD_LABELS[p.method] ?? p.method}
                                {p.paid_on !== d.date && `・${fmtDate(p.paid_on)} に渡した`}）
                                {toInt(p.withholding_amount) > 0 && ` 源泉 ${yen(p.withholding_amount)}`}
                                {toInt(p.deduction_amount) > 0 && ` 控除 ${yen(p.deduction_amount)}`}
                              </div>
                            ))}
                          </>
                        )}
                      </td>
                      <td className="font-bold" style={{ color: Number(d.balance_amount) < 0 ? "var(--color-danger)" : undefined }}>
                        {yen(d.balance_amount)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <p className="text-sm" style={{ color: "var(--color-muted)" }}>
            残り = 報酬の累計 − 渡した額 − 源泉所得税 − その他控除。締め払いは、払った日ではなく対象期間の最終日の行に入ります。
          </p>
        </div>
      )}
    </Modal>
  );
}

function PaymentModal({ statement, businessDate, onClose, onSaved, setSave }: { statement: Statement; businessDate: string | null; onClose: () => void; onSaved: () => Promise<void>; setSave: (s: SaveState) => void }) {
  const [mode, setMode] = useState<"settle" | "manual">(toInt(statement.balance_amount) > 0 ? "settle" : "manual");
  return mode === "settle" ? (
    <SettlementModal statement={statement} onClose={onClose} onSaved={onSaved} setSave={setSave} onManual={() => setMode("manual")} />
  ) : (
    <ManualPaymentModal statement={statement} businessDate={businessDate} onClose={onClose} onSaved={onSaved} setSave={setSave} />
  );
}

/**
 * 締め払い: 期間の残額から控除（店舗の控除項目・契約の控除）と源泉所得税を引いた額を渡す。
 * 金額はすべてサーバーの計算（/api/staff/settlements）をそのまま出す。チェックを変えたら計算し直す。
 */
function SettlementModal({ statement, onClose, onSaved, setSave, onManual }: { statement: Statement; onClose: () => void; onSaved: () => Promise<void>; setSave: (s: SaveState) => void; onManual: () => void }) {
  const [checked, setChecked] = useState<string[] | null>(null);
  const [withholding, setWithholding] = useState("");
  const [pv, setPv] = useState<SettlementPreview | null>(null);
  const [method, setMethod] = useState<"cash" | "bank" | "other">(statement.payment_method === "monthly_bank" ? "bank" : "cash");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  const [changed, setChanged] = useState(false);
  const query =
    `employee=${statement.employee_id}&from=${statement.start_date}&to=${statement.end_date}` +
    (checked !== null ? `&deductions=${checked.join(",")}` : "") +
    (withholding ? `&withholding_amount=${withholding}` : "");
  async function loadPreview() {
    try {
      const d = await api<SettlementPreview>(`/api/staff/settlements?${query}`);
      setPv(d);
      if (checked === null) setChecked(d.deduction_options.filter((o) => o.checked).map((o) => o.code));
      setErr(null);
      setChanged(false);
    } catch (e) {
      setErr(e);
    }
  }
  useEffect(() => {
    loadPreview();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [query]);
  const salaryInput = pv?.withholding_enabled && pv.category === "salary";
  const net = pv ? toInt(pv.net_amount) : 0;
  const options = (pv?.deduction_options ?? []).filter((o) => !o.done);
  return (
    <Modal
      title={`${statement.employee_name} に締め払い（${fmtDate(statement.start_date)}〜${fmtDate(statement.end_date)} 分）`}
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={busy}>
            やめる
          </button>
          {changed ? (
            <button className="btn btn-primary btn-lg" onClick={loadPreview}>
              最新の金額を見る
            </button>
          ) : (
            <button
              className="btn btn-ok btn-lg"
              disabled={busy || !pv || net <= 0}
              onClick={async () => {
                if (!pv) return;
                setBusy(true);
                setSave({ kind: "saving" });
                try {
                  await api("/api/staff/settlements/pay", {
                    method: "POST",
                    idempotencyKey: newIdempotencyKey(),
                    body: {
                      employee_id: statement.employee_id,
                      from: statement.start_date,
                      to: statement.end_date,
                      method,
                      deductions: checked ?? [],
                      expected_amount: String(net),
                      ...(salaryInput && withholding ? { withholding_amount: withholding } : {}),
                      note,
                    },
                  });
                  setSave({ kind: "saved", label: `${statement.employee_name} に ${yen(net)} 渡しました` });
                  await onSaved();
                } catch (e) {
                  setErr(e);
                  setChanged(e instanceof ApiError && e.code === "amount_changed");
                  setSave({ kind: "error", error: e });
                } finally {
                  setBusy(false);
                }
              }}
            >
              {busy ? "記録中…" : `渡した（${yen(net)}）`}
            </button>
          )}
        </>
      }
    >
      <ErrorBox error={err} />
      {!pv && !err && <Spinner />}
      {pv && (
        <div className="space-y-3">
          <div className="card-2 num space-y-0.5">
            <div className="flex justify-between">
              <span>支給対象額（時給分{toInt(pv.statement.send_amount) > 0 ? "＋送り" : ""}＋確定バック）</span>
              <span>{yen(pv.statement.gross_amount)}</span>
            </div>
            {toInt(pv.statement.paid_amount) + toInt(pv.statement.withheld_amount) + toInt(pv.statement.deducted_amount) > 0 && (
              <div className="flex justify-between">
                <span>この期間に精算済み（渡した額・控除など）</span>
                <span>−{yen(toInt(pv.statement.paid_amount) + toInt(pv.statement.withheld_amount) + toInt(pv.statement.deducted_amount))}</span>
              </div>
            )}
            <div className="flex justify-between font-semibold">
              <span>残額</span>
              <span>{yen(pv.remaining_gross)}</span>
            </div>
            {pv.deductions.map((d) => (
              <div key={d.code} className="flex justify-between">
                <span>
                  {d.label}
                  {d.calc === "percent" && `（${Number(d.value)}%）`}
                </span>
                <span>−{yen(d.amount)}</span>
              </div>
            ))}
            {toInt(pv.withholding_amount) > 0 && (
              <div className="flex justify-between">
                <span>源泉所得税</span>
                <span>−{yen(pv.withholding_amount)}</span>
              </div>
            )}
            <div className="flex justify-between font-bold text-2xl pt-1">
              <span>渡す額</span>
              <span style={{ color: "var(--color-warn)" }}>{yen(net)}</span>
            </div>
          </div>
          {options.length > 0 && (
            <div className="space-y-2">
              <div className="font-semibold">今回引くものにチェック</div>
              {options.map((o) => {
                const on = (checked ?? []).includes(o.code);
                return (
                  <label key={o.code} className="card-2 flex items-center gap-3 cursor-pointer text-lg">
                    <input
                      type="checkbox"
                      className="h-6 w-6"
                      checked={on}
                      disabled={busy}
                      onChange={(e) => setChecked(e.target.checked ? [...(checked ?? []), o.code] : (checked ?? []).filter((c) => c !== o.code))}
                    />
                    <span className="flex-1">
                      {o.label} <span className="text-sm" style={{ color: "var(--color-muted)" }}>{Number(o.percent)}%</span>
                    </span>
                    <span className="num">−{yen(o.amount)}</span>
                  </label>
                );
              })}
            </div>
          )}
          {salaryInput && (
            <Field label="源泉所得税（給与計算ソフトで計算した額・円）" hint="給与の所得税は NOXIA では計算しません。なければ空欄のまま。">
              <input className="input" inputMode="numeric" value={withholding} onChange={(e) => setWithholding(e.target.value.replace(/[^\d]/g, ""))} />
            </Field>
          )}
          <div>
            <span className="label">渡し方</span>
            <div className="flex flex-wrap gap-2" role="group" aria-label="渡し方">
              {(
                [
                  ["cash", "レジの現金"],
                  ["bank", "振込"],
                  ["other", "現金（レジ以外）"],
                ] as const
              ).map(([k, label]) => (
                <button key={k} type="button" className={`btn ${method === k ? "btn-primary" : ""}`} onClick={() => setMethod(k)} aria-pressed={method === k}>
                  {label}
                </button>
              ))}
            </div>
          </div>
          <p className="text-sm" style={{ color: "var(--color-muted)" }}>
            {method === "cash"
              ? "いま営業中の営業日のレジから出金します（レジ締めの理論現金から引かれます）。レジを開けていないときは渡せません。"
              : "レジの計算は変わりません。"}
            {" "}支払いは今日の日付で記録し、{fmtDate(statement.start_date)}〜{fmtDate(statement.end_date)} の分として数えます（この期間の残額が 0 になります）。
          </p>
          <Field label="メモ">
            <input className="input" value={note} onChange={(e) => setNote(e.target.value)} />
          </Field>
          <button type="button" className="btn btn-sm btn-ghost" onClick={onManual} disabled={busy}>
            金額を指定して記録する（前払い・その他）
          </button>
          {err != null && !changed && <p className="text-sm" style={{ color: "var(--color-danger)" }}>{errorMessage(err)}</p>}
        </div>
      )}
    </Modal>
  );
}

/** 金額を指定して記録する支払い（前払い・その他。振込・レジ以外の現金）。対象期間を付けて、その期間に数える */
function ManualPaymentModal({ statement, businessDate, onClose, onSaved, setSave }: { statement: Statement; businessDate: string | null; onClose: () => void; onSaved: () => Promise<void>; setSave: (s: SaveState) => void }) {
  const [amount, setAmount] = useState(String(Math.max(0, toInt(statement.balance_amount))));
  const [kind, setKind] = useState("advance");
  const [method, setMethod] = useState<"bank" | "other">("bank");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  return (
    <Modal
      title={`${statement.employee_name} への支払いを記録`}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            キャンセル
          </button>
          <button
            className="btn btn-primary"
            disabled={busy || !amount}
            onClick={async () => {
              setBusy(true);
              setSave({ kind: "saving" });
              try {
                await api("/api/staff/payments", {
                  method: "POST",
                  idempotencyKey: newIdempotencyKey(),
                  body: {
                    employee_id: statement.employee_id,
                    amount: toInt(amount),
                    method,
                    kind,
                    note,
                    ...(businessDate ? { business_date: businessDate } : {}),
                    period_start: statement.start_date,
                    period_end: statement.end_date,
                  },
                });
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
            記録する
          </button>
        </>
      }
    >
      <ErrorBox error={err} />
      <div className="card-2 mb-3 num space-y-0.5">
        <div className="flex justify-between">
          <span>支給対象額</span>
          <span>{yen(statement.gross_amount)}</span>
        </div>
        <div className="flex justify-between">
          <span>渡した額（日払いなど）</span>
          <span>−{yen(statement.paid_amount)}</span>
        </div>
        <div className="flex justify-between font-bold text-lg">
          <span>残額</span>
          <span>{yen(statement.balance_amount)}</span>
        </div>
        <div className="text-sm" style={{ color: "var(--color-muted)" }}>
          {fmtDate(statement.start_date)}〜{fmtDate(statement.end_date)} の分として数えます。控除（厚生費など）は引きません。残額をまとめて渡すときは「締め払い」を使ってください。
        </div>
      </div>
      <p className="text-sm mb-2" style={{ color: "var(--color-muted)" }}>
        ここではレジの現金から出す支払いは記録できません（レジから渡すときは「締め払い」か、レジ締めの画面の「日払い・前払い」）。
      </p>
      <div className="space-y-3">
        <div>
          <span className="label">渡し方</span>
          <div className="flex flex-wrap gap-2" role="group" aria-label="渡し方">
            <button type="button" className={`btn btn-sm ${method === "bank" ? "btn-primary" : ""}`} onClick={() => setMethod("bank")} aria-pressed={method === "bank"}>
              振込
            </button>
            <button type="button" className={`btn btn-sm ${method === "other" ? "btn-primary" : ""}`} onClick={() => setMethod("other")} aria-pressed={method === "other"}>
              現金（レジ以外。封筒・オーナーの手元など）
            </button>
          </div>
        </div>
        <Field label="種別">
          <select className="input" value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="advance">前払い</option>
            <option value="settlement">締め支払い（残額）</option>
            <option value="other">その他</option>
          </select>
        </Field>
        <Field label="金額（円）">
          <input className="input input-lg" inputMode="numeric" value={amount} onChange={(e) => setAmount(e.target.value.replace(/[^\d]/g, ""))} />
        </Field>
        <Field label="メモ">
          <input className="input" value={note} onChange={(e) => setNote(e.target.value)} />
        </Field>
      </div>
    </Modal>
  );
}
