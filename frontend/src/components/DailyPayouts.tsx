"use client";

import { useEffect, useRef, useState } from "react";
import { api, ApiError, downloadFile, errorMessage, newIdempotencyKey } from "@/lib/api";
import { fmtMinutes, fmtTime, fmtWorked, toInt, yen } from "@/lib/format";
import { fmtElapsed, UNDO_REASON } from "@/lib/pos";
import type { CustomPayMonth, DailyPayout, DailyPayoutList, DailyPayoutNames, PayoutDeductionOption, PayoutDeductionRow } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";
import { useNow } from "@/lib/useServerClock";
import { useSession } from "@/lib/session";
import { ShiftTimeDialog } from "./ShiftTimeDialog";
import { useToast } from "./Toast";
import { ErrorBox, Modal, NumberPad, Spinner } from "./ui";

type PayResult = {
  payout: DailyPayout;
  cash_movement_id: number;
  amount: string;
  carry_amount: string;
  withholding_amount: string;
  other_deduction_amount: string;
  other_deductions: PayoutDeductionRow[];
  /** お渡しにプラスした額 */
  addition_amount?: string;
};
/** addition: お渡しにプラスする額（会社ごと）。additionReason: その理由（任意） */
type PayRequest = { amount?: number; deductions: string[]; expected: number; addition?: number; additionReason?: string };
/** その日に額を決める日払い（/api/staff/daily-payouts/custom）の結果 */
type CustomPayResult = {
  cash_movement_id: number;
  amount: string;
  withholding_amount: string;
  other_deductions: PayoutDeductionRow[];
  month: CustomPayMonth;
};
/** deductions: チェックした控除（null = 触っていない → サーバーの「最初からチェック」のまま） */
type CustomPayRequest = { amount: number; deductions: string[] | null; expectedAvailable: string };

/** その日に額を決める日払いの人か（店舗設定「日払いの額をその日に決める」） */
function customPlan(r: DailyPayout) {
  return r.pay_plan === "daily_custom";
}

/** 今渡す分の源泉所得税・その他控除（サーバー計算・店舗の控除項目は既定のチェックのまま）。未精算がなければ 0 */
function pendingDeductions(r: DailyPayout) {
  const t = r.tax;
  const active = t && toInt(r.remaining_gross) > 0;
  return { tax: active ? toInt(t.withholding_amount) : 0, other: active ? toInt(t.other_deduction_amount) : 0 };
}

/** 渡し済み・今回の控除の名前（「備品代・厚生費」など） */
function deductionLabels(r: DailyPayout) {
  const names = [...r.payments.flatMap((p) => p.deduction_items.map((d) => d.label)), ...(r.tax?.other_deductions.map((d) => d.label) ?? [])];
  return [...new Set(names)].join("・") || "その他控除";
}

/**
 * 店舗の控除項目（備品代など）のチェック。
 * お渡し額 = サーバーが出した「どれもチェックしないときの額」− チェックした項目の額 − 端数（店舗設定の単位未満を切り捨て。
 * 切り捨てると 0 円以下になるときは切り捨てない）。サーバーも同じ計算をして、送った expected_amount と照合する（違えば渡さない）
 */
function useDeductionChecks(row: DailyPayout) {
  const options = (row.tax?.deduction_options ?? []).filter((o) => !o.done);
  // 触った項目だけ覚える。触っていない項目はサーバーの「最初からチェック」のまま（プラスの見込みであとから出てきた項目にもチェックが入る）
  const [touched, setTouched] = useState<Record<string, boolean>>({});
  const checked = options.filter((o) => touched[o.code] ?? o.checked).map((o) => o.code);
  const setChecked = (codes: string[]) => setTouched({ ...touched, ...Object.fromEntries(options.map((o) => [o.code, codes.includes(o.code)])) });
  const picked = options.filter((o) => checked.includes(o.code));
  const before = row.tax ? toInt(row.tax.net_without_options) - picked.reduce((s, o) => s + toInt(o.amount), 0) : toInt(row.remaining_amount);
  const unit = row.tax && toInt(row.remaining_gross) > 0 ? row.tax.rounding_unit || 1 : 1;
  const cutRaw = unit > 1 && before > 0 ? before % unit : 0;
  const cut = before - cutRaw > 0 ? cutRaw : 0;
  const net = before - cut;
  const fixed = toInt(row.remaining_gross) > 0 ? (row.tax?.other_deductions ?? []).filter((d) => !d.optional) : [];
  // 今日渡す額: 日払い＋締め払いの人は 1日の日払いの額まで（サーバーも同じ計算で渡す）。残りは締めに回す
  const payNow = settlementPlan(row) ? Math.max(0, Math.min(toInt(row.daily_fixed_remaining), net)) : net;
  return { options, checked, setChecked, picked, fixed, cut, unit, net, payNow, carry: Math.max(0, net - payNow) };
}

/** 日払い＋締め払いの人か */
function settlementPlan(r: DailyPayout) {
  return r.pay_plan === "daily_settlement";
}

function DeductionChecks({ options, checked, onChange, disabled }: { options: PayoutDeductionOption[]; checked: string[]; onChange: (codes: string[]) => void; disabled?: boolean }) {
  if (options.length === 0) return null;
  return (
    <div className="space-y-2 text-left">
      <div className="text-lg font-semibold">今回引くものにチェック</div>
      {options.map((o) => {
        const on = checked.includes(o.code);
        return (
          <label
            key={o.code}
            className="card-2 flex items-center gap-3 cursor-pointer text-xl"
            style={on ? { borderColor: "var(--color-warn)", borderWidth: 2 } : undefined}
          >
            <input
              type="checkbox"
              className="h-7 w-7 shrink-0"
              checked={on}
              disabled={disabled}
              onChange={(e) => onChange(e.target.checked ? [...checked, o.code] : checked.filter((c) => c !== o.code))}
            />
            <span className="flex-1">
              {o.label}
              <span className="text-base ml-1" style={{ color: "var(--color-muted)" }}>
                {Number(o.percent)}%
              </span>
            </span>
            <span className="num font-bold">−{yen(o.amount)}</span>
          </label>
        );
      })}
    </div>
  );
}

/** 源泉所得税の状態の小さな表示（営業中の画面なので短く） */
function TaxNote({ r }: { r: DailyPayout }) {
  const t = r.tax;
  if (!t || r.status === "absent") return null;
  if (t.status === "needs_review")
    return (
      <div className="text-base font-semibold" style={{ color: "var(--color-warn)" }} title={t.reasons.join("\n")}>
        ⚠ 税務区分の確認待ち（源泉所得税は引いていません。オーナーが確認します）
      </div>
    );
  if (t.status === "external")
    return (
      <div className="text-sm" style={{ color: "var(--color-muted)" }}>
        給与（所得税は給与計算ソフトで計算）
      </div>
    );
  return null;
}

const STATUS: Record<DailyPayout["status"], { label: string; cls: string }> = {
  absent: { label: "未出勤", cls: "badge" },
  working: { label: "勤務中", cls: "badge badge-accent" },
  ready: { label: "お渡し待ち", cls: "badge badge-warn" },
  partial: { label: "一部渡し済み", cls: "badge badge-warn" },
  paid: { label: "✓ お渡し済み", cls: "badge badge-ok" },
  nothing: { label: "お渡しなし", cls: "badge" },
  missing_wage: { label: "時給未設定", cls: "badge badge-danger" },
  monthly: { label: "月払い（締めで渡す）", cls: "badge badge-accent" },
  custom: { label: "退勤済み", cls: "badge" },
};

/**
 * 本日の出勤・退勤とお渡し（日払い）。
 * 退勤するとお渡し額（時給×勤務時間＋確定バック）が出て、「渡した」でレジ出金と支払記録が同時に1件作られる。
 * compact: 日締め画面用（未出勤の人は出さない・出勤ボタンなし）
 * namesOnly: 「給与・支払い」の画面用。開いた時点では名前と状態だけを出し（金額は読み込まない）、名前を押した 1 人だけ明細を読んで出す。
 *            一度に開くのは 1 人。渡したら明細を閉じる。ほかの画面・タブへ移ると（この部品が外れて）閉じた状態に戻る
 */
export function DailyPayoutBoard({ compact, workDate, onChanged, namesOnly }: { compact?: boolean; workDate?: string; onChanged?: () => void; namesOnly?: boolean }) {
  const dateQuery = workDate ? `date=${workDate}` : "";
  const listPath = `/api/staff/daily-payouts${dateQuery ? `?${dateQuery}` : ""}`;
  const onePath = (employeeId: number) => `/api/staff/daily-payouts?employee=${employeeId}${dateQuery ? `&${dateQuery}` : ""}`;
  const q = useLoad<DailyPayoutList>(namesOnly ? null : listPath, [], { intervalMs: 30000 });
  // 名前だけの一覧（金額なし）と、開いている 1 人の明細
  const names = useLoad<DailyPayoutNames>(namesOnly ? `/api/staff/daily-payouts?view=names${dateQuery ? `&${dateQuery}` : ""}` : null, [], { intervalMs: 30000 });
  const [openId, setOpenId] = useState<number | null>(null);
  const one = useLoad<DailyPayoutList>(namesOnly && openId !== null ? onePath(openId) : null, [], { intervalMs: 30000 });
  // トーストの「取り消す」など、あとから呼ばれる処理が古い読み込み先を使わないように、いまの読み込みを持っておく
  const loads = useRef({ q, names, one, openId });
  loads.current = { q, names, one, openId };
  const toast = useToast();
  // 名前だけの一覧: ほかの画面・タブへ移るときは、金額の入った通知（「○○さんに ¥… 渡しました」）も一緒に消す
  const hideToast = toast.hide;
  useEffect(() => (namesOnly ? () => hideToast() : undefined), [namesOnly, hideToast]);
  const now = useNow(15000);
  const [busy, setBusy] = useState<number | null>(null);
  const [payTarget, setPayTarget] = useState<{ row: DailyPayout; greeting?: boolean; plus?: boolean } | null>(null);
  const [customTarget, setCustomTarget] = useState<DailyPayout | null>(null);
  // その日に額を決める日払い: 金額を入れて渡す
  const [monthTarget, setMonthTarget] = useState<{ row: DailyPayout; greeting?: boolean } | null>(null);
  const [undoTarget, setUndoTarget] = useState<DailyPayout | null>(null);
  // ドライバー（送り 1 件の額がある人）は退勤のときに送り件数を聞く
  const [sendTarget, setSendTarget] = useState<DailyPayout | null>(null);
  // 勤怠を直す・取り消す（ほかの人の勤怠を操作できる人だけ）
  const { can } = useSession();
  const canFixShifts = can("attendance.manage");
  const [shiftTarget, setShiftTarget] = useState<{ shiftId: number; employeeName: string } | null>(null);
  const [err, setErr] = useState<unknown>(null);

  /** closeDetail: 名前だけの一覧で、開いていた明細を閉じる（渡したあと。次の人に前の人の額を見せない） */
  async function refresh(closeDetail = false) {
    const cur = loads.current;
    if (!namesOnly) await cur.q.reload();
    else if (closeDetail) {
      setOpenId(null);
      await cur.names.reload();
    } else await Promise.all([cur.names.reload(), cur.one.reload()]);
    onChanged?.();
  }

  async function clock(row: DailyPayout, action: "in" | "out" | "break", sendCount?: number) {
    if (action === "out" && row.send_rate && sendCount === undefined) {
      setSendTarget(row);
      return;
    }
    setBusy(row.employee_id);
    setErr(null);
    try {
      if (action === "in") await api("/api/staff/shifts/clock-in", { method: "POST", idempotencyKey: newIdempotencyKey(), body: { employee_id: row.employee_id } });
      else if (action === "out")
        await api(`/api/staff/shifts/${row.open_shift_id}/clock-out`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: sendCount !== undefined ? { send_count: sendCount } : {} });
      else await api(`/api/staff/shifts/${row.open_shift_id}/break`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { action: row.on_break ? "end" : "start" } });
      let after: DailyPayout | undefined;
      if (namesOnly) {
        // 名前だけの一覧: 押した 1 人の分だけ読み直す
        const [d] = await Promise.all([api<DailyPayoutList>(onePath(row.employee_id)), loads.current.names.reload()]);
        if (loads.current.openId === row.employee_id) loads.current.one.setData(d);
        after = d.rows.find((r) => r.employee_id === row.employee_id);
      } else {
        const list = await api<DailyPayoutList>(listPath);
        q.setData(list);
        after = list.rows.find((r) => r.employee_id === row.employee_id);
      }
      onChanged?.();
      if (action === "in") toast.show({ message: `${row.employee_name}さん 出勤しました` });
      if (action === "break") toast.show({ message: `${row.employee_name}さん ${row.on_break ? "休憩終了" : "休憩開始"}`, tone: "info" });
      if (action === "out") {
        // 退勤したら、そのままお渡し額を出す（その日に額を決める日払いの人は、金額を入れる画面。渡さなくてもよい）
        if (after && (after.status === "ready" || after.status === "partial")) setPayTarget({ row: after, greeting: true });
        else if (after && after.status === "custom" && after.month && toInt(after.month.available_amount) > 0) setMonthTarget({ row: after, greeting: true });
        else
          toast.show({
            message:
              `${row.employee_name}さん 退勤しました` +
              (sendCount !== undefined ? `（送り ${sendCount}件）` : "") +
              (after?.status === "monthly" ? "・月払いなので今日は渡しません" : ""),
          });
      }
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(null);
    }
  }

  async function pay(row: DailyPayout, req: PayRequest) {
    const body: Record<string, unknown> = { employee_id: row.employee_id, work_date: row.work_date, expected_amount: String(req.expected), deductions: req.deductions };
    if (req.amount !== undefined) body.amount = req.amount;
    if (req.addition) {
      body.addition = req.addition;
      if (req.additionReason) body.addition_reason = req.additionReason;
    }
    const r = await api<PayResult>("/api/staff/daily-payouts/pay", { method: "POST", idempotencyKey: newIdempotencyKey(), body });
    await refresh(true);
    toast.show({
      message:
        `${row.employee_name}さんに ${yen(r.amount)} 渡しました（レジから出金）` +
        (toInt(r.addition_amount) > 0 ? `・うちプラス ${yen(r.addition_amount)}` : "") +
        (settlementPlan(row) && toInt(r.carry_amount) > 0 ? `・残り ${yen(r.carry_amount)} は締めで渡します` : "") +
        (toInt(r.withholding_amount) > 0 ? `・源泉所得税 ${yen(r.withholding_amount)} は預り金` : "") +
        (r.other_deductions.length > 0 ? `・${r.other_deductions.map((d) => `${d.label} ${yen(d.amount)}`).join("・")} を差し引き` : ""),
      action: {
        label: "取り消す",
        onClick: async () => {
          try {
            await api(`/api/cash/movements/${r.cash_movement_id}/void`, { method: "POST", body: { reason: UNDO_REASON } });
            await refresh();
            toast.show({ message: "お渡しを取り消しました", tone: "info" });
          } catch (e) {
            toast.show({ message: `取り消せませんでした: ${errorMessage(e)}`, tone: "error" });
          }
        },
      },
    });
  }

  /** その日に額を決める日払い: 月の残りから、入れた額をレジの現金で渡す */
  async function payCustom(row: DailyPayout, req: CustomPayRequest) {
    const body: Record<string, unknown> = { employee_id: row.employee_id, amount: req.amount, expected_available: req.expectedAvailable };
    if (req.deductions !== null) body.deductions = req.deductions;
    const r = await api<CustomPayResult>("/api/staff/daily-payouts/custom", { method: "POST", idempotencyKey: newIdempotencyKey(), body });
    await refresh(true);
    toast.show({
      message:
        `${row.employee_name}さんに ${yen(r.amount)} 渡しました（レジから出金）・今月の残り ${yen(r.month.available_amount)}` +
        (toInt(r.withholding_amount) > 0 ? `・源泉所得税 ${yen(r.withholding_amount)} は預り金` : "") +
        (r.other_deductions.length > 0 ? `・${r.other_deductions.map((d) => `${d.label} ${yen(d.amount)}`).join("・")} を差し引き` : ""),
      action: {
        label: "取り消す",
        onClick: async () => {
          try {
            await api(`/api/cash/movements/${r.cash_movement_id}/void`, { method: "POST", body: { reason: UNDO_REASON } });
            await refresh();
            toast.show({ message: "お渡しを取り消しました", tone: "info" });
          } catch (e) {
            toast.show({ message: `取り消せませんでした: ${errorMessage(e)}`, tone: "error" });
          }
        },
      },
    });
  }

  if (namesOnly ? names.loading : q.loading) return <Spinner label="出勤者を読み込み中…" />;
  const data = q.data;
  const rows = (data?.rows ?? []).filter((r) => !compact || r.status !== "absent");
  const nameRows = (names.data?.rows ?? []).filter((r) => !compact || r.status !== "absent");
  const badgeStyle = { fontSize: "1.05rem", padding: "6px 12px" };

  /** 1 人分のカード（明細・お渡し額・ボタン）。onClose: 名前だけの一覧で開いた明細を閉じる */
  const card = (r: DailyPayout, onClose?: () => void) => {
    const st = STATUS[r.status];
    const open = r.shifts.find((s) => !s.clock_out);
    const due = r.status === "ready" || r.status === "partial";
    // その日に額を決める日払い: お渡し待ちにしない。今月の残りを出して、渡すときに金額を入れる
    const custom = customPlan(r);
    const month = custom && !r.working ? r.month : undefined;
    const paidToday = custom && toInt(r.paid_amount) > 0;
    const available = month ? toInt(month.available_amount) : 0;
    // お渡しのプラス（会社ごと）: 未渡しの額に関係なく、給与を足して渡す（渡し済みの人にも出す）
    const plusButton = r.payout_addition ? (
      <button className="btn btn-lg w-full" data-testid="payout-plus" onClick={() => setPayTarget({ row: r, plus: true })}>
        ＋ 金額をプラスして渡す
      </button>
    ) : null;
    return (
      <div
        key={r.employee_id}
        className="card space-y-2"
        style={due ? { borderColor: "var(--color-warn)", borderWidth: 2 } : r.status === "paid" ? { borderColor: "var(--color-ok)" } : onClose ? { borderColor: "var(--color-accent)", borderWidth: 2 } : undefined}
      >
        <div className="flex items-center justify-between gap-2">
          {onClose ? (
            <button type="button" className="text-left flex-1" onClick={onClose} aria-expanded="true">
              <span className="text-3xl font-bold">{r.employee_name}</span>
            </button>
          ) : (
            <div className="text-3xl font-bold">{r.employee_name}</div>
          )}
          <span className={paidToday && r.status === "custom" ? "badge badge-ok" : st.cls} style={{ fontSize: "1rem", padding: "6px 10px" }}>
            {r.on_break
              ? "休憩中"
              : paidToday && r.status === "custom"
                ? "✓ 本日渡した"
                : r.status === "paid" && settlementPlan(r) && toInt(r.carry_amount) > 0
                  ? "✓ 日払い済み"
                  : st.label}
          </span>
        </div>
        {custom && (
          <div className="text-base" style={{ color: "var(--color-muted)" }}>
            日払いは、その日に決めた額を渡します（渡さない日があってもOK・残りは月末締め）
          </div>
        )}
        {settlementPlan(r) && (
          <div className="text-base" style={{ color: "var(--color-muted)" }}>
            日払い＋締め払い（1日 {yen(r.daily_fixed_amount)}）
          </div>
        )}
        {r.pay_plan === "monthly" && (
          <div className="text-base" style={{ color: "var(--color-muted)" }}>
            {r.payment_method_label}。今日は渡しません（月末に「支払集計・締め払い」で渡します）。
          </div>
        )}

        {r.status === "absent" && !compact && (
          <button className="btn btn-xl btn-ok w-full" disabled={busy !== null} onClick={() => clock(r, "in")}>
            {busy === r.employee_id ? "記録中…" : "出勤"}
          </button>
        )}

        {r.working && open && (
          <>
            <div className="text-lg num">
              {fmtTime(open.clock_in)} から ・ <strong className="text-2xl">{fmtElapsed(open.clock_in, now)}</strong> 勤務中
            </div>
            <div className="grid grid-cols-2 gap-2">
              <button className="btn btn-lg" disabled={busy !== null} onClick={() => clock(r, "break")}>
                {r.on_break ? "休憩終了" : "休憩開始"}
              </button>
              <button className="btn btn-lg btn-danger" disabled={busy !== null} onClick={() => clock(r, "out")}>
                {busy === r.employee_id ? "記録中…" : "退勤"}
              </button>
            </div>
          </>
        )}

        {!r.working && r.status !== "absent" && (
          <div className="text-lg num space-y-0.5">
            <div className="flex justify-between">
              <span>
                勤務 {fmtWorked(r.worked_minutes, r.pay_minutes)}
                {r.shifts.length > 0 && (
                  <span className="text-base ml-1" style={{ color: "var(--color-muted)" }}>
                    （{r.shifts.map((s) => `${fmtTime(s.clock_in)}〜${fmtTime(s.clock_out)}`).join("、")}）
                  </span>
                )}
              </span>
              <span>{yen(r.wage_amount)}</span>
            </div>
            {(r.send_rate || r.send_count > 0) && (
              <div className="flex justify-between">
                <span>送り {r.send_count}件</span>
                <span>{yen(r.send_amount)}</span>
              </div>
            )}
            <div className="flex justify-between">
              <span>バック</span>
              <span>{yen(r.back_confirmed)}</span>
            </div>
            {toInt(r.addition_amount) > 0 && (
              <div className="flex justify-between">
                <span>プラス</span>
                <span>{yen(r.addition_amount)}</span>
              </div>
            )}
            {toInt(r.back_pending) > 0 && (
              <div className="text-base" style={{ color: "var(--color-muted)" }}>
                ※ 未確定のバック {yen(r.back_pending)}（未会計・ツケ回収待ち）は含みません
              </div>
            )}
            {(toInt(r.withheld_amount) > 0 || pendingDeductions(r).tax > 0) && (
              <div className="flex justify-between">
                <span>源泉所得税（お店が預かる）</span>
                <span>−{yen(toInt(r.withheld_amount) + pendingDeductions(r).tax)}</span>
              </div>
            )}
            {(toInt(r.deducted_amount) > 0 || pendingDeductions(r).other > 0) && (
              <div className="flex justify-between">
                <span>{deductionLabels(r)}</span>
                <span>−{yen(toInt(r.deducted_amount) + pendingDeductions(r).other)}</span>
              </div>
            )}
            {toInt(r.paid_amount) > 0 && (
              <div className="flex justify-between" style={{ color: "var(--color-ok)" }}>
                <span>{custom ? "本日渡した" : "お渡し済み"}</span>
                <span>{yen(r.paid_amount)}</span>
              </div>
            )}
            <TaxNote r={r} />
          </div>
        )}

        {r.status === "missing_wage" && (
          <p className="text-lg font-bold" style={{ color: "var(--color-danger)" }}>
            時給が未設定のため計算できません。オーナーが「従業員管理」で時給を設定してください。
          </p>
        )}

        {due && (
          <>
            <div className="flex items-baseline justify-between pt-1">
              <span className="text-xl">{settlementPlan(r) ? "お渡し（日払い）" : "お渡し"}</span>
              <span className="font-bold num" style={{ fontSize: "2.6rem", lineHeight: 1.1, color: "var(--color-warn)" }}>
                {yen(r.daily_due_amount)}
              </span>
            </div>
            {settlementPlan(r) && toInt(r.carry_amount) > 0 && (
              <div className="flex justify-between text-lg num" style={{ color: "var(--color-accent)" }}>
                <span>締めに回す</span>
                <span>{yen(r.carry_amount)}</span>
              </div>
            )}
            <button className="btn btn-xl btn-ok w-full" onClick={() => setPayTarget({ row: r })}>
              渡した（{yen(r.daily_due_amount)}）
            </button>
            {plusButton}
            <button className="btn btn-sm btn-ghost w-full" onClick={() => setCustomTarget(r)}>
              {r.payout_addition ? "一部だけ渡す" : "金額を変えて渡す"}
            </button>
          </>
        )}
        {!due && (r.status === "paid" || r.status === "nothing") && plusButton}

        {month && r.status !== "absent" && (
          <>
            <div className="card-2 text-lg num space-y-0.5">
              <div className="flex justify-between">
                <span>今月の累計（{month.worked_days}日）</span>
                <span>{yen(month.gross_amount)}</span>
              </div>
              <div className="flex justify-between">
                <span>今月渡した額</span>
                <span>−{yen(month.paid_amount)}</span>
              </div>
              {toInt(month.withheld_amount) + toInt(month.deducted_amount) > 0 && (
                <div className="flex justify-between">
                  <span>控除・源泉所得税（引いた分）</span>
                  <span>−{yen(toInt(month.withheld_amount) + toInt(month.deducted_amount))}</span>
                </div>
              )}
              {toInt(month.other_deduction_amount) + toInt(month.withholding_amount) > 0 && (
                <div className="flex justify-between">
                  <span>控除・源泉所得税（これから引く分）</span>
                  <span>−{yen(toInt(month.other_deduction_amount) + toInt(month.withholding_amount))}</span>
                </div>
              )}
              <div className="flex items-baseline justify-between pt-1">
                <span className="text-xl">今月の残り</span>
                <span className="font-bold" style={{ fontSize: "2.2rem", lineHeight: 1.1, color: "var(--color-accent)" }}>
                  {yen(month.available_amount)}
                </span>
              </div>
            </div>
            {available > 0 && r.status !== "missing_wage" && (
              <button className="btn btn-xl btn-ok w-full" onClick={() => setMonthTarget({ row: r })}>
                日払いを渡す（金額を入れる）
              </button>
            )}
          </>
        )}
        {month && r.status === "absent" && available > 0 && (
          <div className="flex items-center justify-between gap-2 text-lg num">
            <span>
              今月の残り <strong>{yen(month.available_amount)}</strong>
            </span>
            <button className="btn btn-sm" onClick={() => setMonthTarget({ row: r })}>
              日払いを渡す
            </button>
          </div>
        )}
        {month?.previous && toInt(month.previous.balance_amount) > 0 && (
          <div className="text-base num" style={{ color: "var(--color-warn)" }}>
            先月の残り {yen(month.previous.balance_amount)}（「支払集計・締め払い」で期間を「先月」にして渡します）
          </div>
        )}

        {r.status === "paid" && settlementPlan(r) && toInt(r.carry_amount) > 0 && (
          <div className="flex justify-between text-lg num" style={{ color: "var(--color-accent)" }}>
            <span>締めに回す</span>
            <span>{yen(r.carry_amount)}</span>
          </div>
        )}
        {(r.status === "paid" || (paidToday && !r.working)) && (
          <div className="flex items-center justify-between">
            <span className="text-2xl font-bold num" style={{ color: "var(--color-ok)" }}>
              ✓ {yen(r.paid_amount)}
              <span className="text-base font-normal ml-2">{r.payments.map((p) => fmtTime(p.paid_at)).join("・")}</span>
            </span>
            <span className="flex gap-1">
              <button
                className="btn btn-sm btn-ghost"
                onClick={() => downloadFile(`/api/accounting/daily-payouts.pdf?date=${r.work_date}&employee=${r.employee_id}`).catch(setErr)}
              >
                精算書
              </button>
              <button className="btn btn-sm btn-ghost" onClick={() => setUndoTarget(r)}>
                取り消す
              </button>
            </span>
          </div>
        )}
        {canFixShifts && r.shifts.length > 0 && (
          <div className="flex flex-wrap gap-1">
            {r.shifts.map((s) => (
              <button
                key={s.shift_id}
                type="button"
                className="btn btn-sm btn-ghost"
                data-testid="payout-shift-fix"
                onClick={() => setShiftTarget({ shiftId: s.shift_id, employeeName: r.employee_name })}
              >
                {r.shifts.length > 1 ? `${fmtTime(s.clock_in)}〜${s.clock_out ? fmtTime(s.clock_out) : ""} の` : ""}勤怠を直す・取り消す
              </button>
            ))}
          </div>
        )}
        {onClose && (
          <button type="button" className="btn w-full" onClick={onClose}>
            閉じる
          </button>
        )}
      </div>
    );
  };

  return (
    <div className="space-y-3">
      <ErrorBox error={(namesOnly ? names.error : q.error) || err} onRetry={() => (namesOnly ? names.reload(false) : q.reload(false))} />
      {namesOnly && names.data && (
        <div className="flex flex-wrap items-center gap-2 text-lg">
          {names.data.counts.unpaid_count > 0 && (
            <span className="badge badge-warn" style={badgeStyle}>
              お渡し待ち {names.data.counts.unpaid_count}名
            </span>
          )}
          {names.data.counts.working_count > 0 && (
            <span className="badge badge-accent" style={badgeStyle}>
              勤務中 {names.data.counts.working_count}名
            </span>
          )}
          {names.data.counts.previous_count > 0 && (
            <span className="badge badge-warn" style={badgeStyle}>
              先月の残りがある人 {names.data.counts.previous_count}名
            </span>
          )}
          {names.data.counts.tax_review_count > 0 && (
            <span className="badge badge-warn" style={badgeStyle}>
              税務区分の確認待ち {names.data.counts.tax_review_count}名
            </span>
          )}
          <span className="text-base" style={{ color: "var(--color-muted)" }}>
            名前を押すと、その人の明細とお渡し額が出ます。
          </span>
          {names.data.has_payments && (
            <button className="btn btn-sm ml-auto" onClick={() => downloadFile(`/api/accounting/daily-payouts.pdf?date=${names.data!.work_date}`).catch(setErr)}>
              日払い精算書（PDF）
            </button>
          )}
        </div>
      )}
      {data && (
        <div className="flex flex-wrap gap-2 text-lg">
          <span className="badge" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
            {data.daily_pay_custom ? "本日の報酬" : "お渡し合計"} <strong className="num ml-1">{yen(data.totals.gross)}</strong>
          </span>
          <span className="badge badge-ok" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
            {data.daily_pay_custom ? "本日渡した" : "お渡し済み"} <strong className="num ml-1">{yen(data.totals.paid)}</strong>
          </span>
          {data.custom_totals.count > 0 && (
            <span className="badge badge-accent" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
              今月の残り（全員） <strong className="num ml-1">{yen(data.custom_totals.available)}</strong>
            </span>
          )}
          {data.custom_totals.previous_count > 0 && (
            <span className="badge badge-warn" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
              先月の残り {data.custom_totals.previous_count}名 <strong className="num ml-1">{yen(data.custom_totals.previous_balance)}</strong>
            </span>
          )}
          {data.totals.unpaid_count > 0 && (
            <span className="badge badge-warn" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
              お渡し待ち {data.totals.unpaid_count}名 <strong className="num ml-1">{yen(data.totals.remaining)}</strong>
            </span>
          )}
          {toInt(data.totals.carry) > 0 && (
            <span className="badge badge-accent" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
              締めに回す <strong className="num ml-1">{yen(data.totals.carry)}</strong>
            </span>
          )}
          {data.totals.working_count > 0 && (
            <span className="badge badge-accent" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
              勤務中 {data.totals.working_count}名
            </span>
          )}
          {toInt(data.totals.withheld) > 0 && (
            <span className="badge" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
              源泉所得税（預り） <strong className="num ml-1">{yen(data.totals.withheld)}</strong>
            </span>
          )}
          {data.totals.tax_review_count > 0 && (
            <span className="badge badge-warn" style={{ fontSize: "1.05rem", padding: "6px 12px" }}>
              税務区分の確認待ち {data.totals.tax_review_count}名
            </span>
          )}
          {rows.some((r) => r.payments.length > 0) && (
            <button className="btn btn-sm ml-auto" onClick={() => downloadFile(`/api/accounting/daily-payouts.pdf?date=${data.work_date}`).catch(setErr)}>
              日払い精算書（PDF）
            </button>
          )}
        </div>
      )}
      {(namesOnly ? nameRows : rows).length === 0 && (
        <p className="text-lg" style={{ color: "var(--color-muted)" }}>
          {compact ? "本日の出勤者はいません。" : "この店舗に配属されている従業員がいません。"}
        </p>
      )}
      {namesOnly ? (
        // 名前だけの一覧: 押した 1 人だけ明細を読んで出す（ほかの人の金額は読み込んでいない）
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3 items-start">
          {nameRows.map((n) => {
            if (openId === n.employee_id) {
              const r = one.data?.rows.find((x) => x.employee_id === n.employee_id);
              if (r) return card(r, () => setOpenId(null));
              return (
                <div key={n.employee_id} className="card space-y-2" style={{ borderColor: "var(--color-accent)", borderWidth: 2 }}>
                  <button type="button" className="text-left w-full" onClick={() => setOpenId(null)} aria-expanded="true">
                    <span className="text-3xl font-bold">{n.employee_name}</span>
                  </button>
                  {one.error ? <ErrorBox error={one.error} onRetry={() => one.reload(false)} /> : <Spinner label="明細を読み込み中…" />}
                  <button type="button" className="btn w-full" onClick={() => setOpenId(null)}>
                    閉じる
                  </button>
                </div>
              );
            }
            const st = STATUS[n.status];
            const paidCustom = n.status === "custom" && n.paid_today;
            const due = n.status === "ready" || n.status === "partial";
            return (
              <button
                key={n.employee_id}
                type="button"
                className="card flex items-center justify-between gap-2 w-full text-left"
                style={{ minHeight: 84, ...(due ? { borderColor: "var(--color-warn)", borderWidth: 2 } : n.status === "paid" ? { borderColor: "var(--color-ok)" } : {}) }}
                onClick={() => setOpenId(n.employee_id)}
                aria-expanded="false"
              >
                <span className="text-3xl font-bold">{n.employee_name}</span>
                <span className={paidCustom ? "badge badge-ok" : st.cls} style={{ fontSize: "1rem", padding: "6px 10px" }}>
                  {n.on_break ? "休憩中" : paidCustom ? "✓ 本日渡した" : st.label}
                </span>
              </button>
            );
          })}
        </div>
      ) : (
        <div className={`grid grid-cols-1 md:grid-cols-2 ${compact ? "" : "xl:grid-cols-3"} gap-3`}>{rows.map((r) => card(r))}</div>
      )}
      {namesOnly
        ? names.data && (
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              {one.data?.notice} 渡した金額はレジの現金出金（日払い）として記録され、レジ締めの理論現金から差し引かれます。ほかの画面に移ると、開いていた明細は閉じます。
            </p>
          )
        : data && (
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              {data.notice} 渡した金額はレジの現金出金（日払い）として記録され、レジ締めの理論現金から差し引かれます。
            </p>
          )}

      {payTarget && (
        <PayConfirm
          row={payTarget.row}
          greeting={payTarget.greeting}
          plus={payTarget.plus}
          previewBase={onePath(payTarget.row.employee_id)}
          onClose={() => setPayTarget(null)}
          onPay={async (req) => {
            await pay(payTarget.row, req);
            setPayTarget(null);
          }}
          onReload={async () => {
            await refresh();
            setPayTarget(null);
          }}
        />
      )}
      {shiftTarget && (
        <ShiftTimeDialog
          target={{ kind: "edit", shiftId: shiftTarget.shiftId, employeeName: shiftTarget.employeeName }}
          onClose={() => setShiftTarget(null)}
          onSaved={async () => {
            const name = shiftTarget.employeeName;
            setShiftTarget(null);
            await refresh();
            toast.show({ message: `${name}さんの勤怠を直しました` });
          }}
          onVoided={async (v) => {
            setShiftTarget(null);
            await refresh();
            toast.show({ message: `${v.employee_name}さんの勤怠を取り消しました`, tone: "info" });
          }}
        />
      )}
      {sendTarget && (
        <SendCountModal
          row={sendTarget}
          onClose={() => setSendTarget(null)}
          onConfirm={async (n) => {
            const row = sendTarget;
            setSendTarget(null);
            await clock(row, "out", n);
          }}
        />
      )}
      {customTarget && (
        <CustomPay
          row={customTarget}
          onClose={() => setCustomTarget(null)}
          onPay={async (req) => {
            await pay(customTarget, req);
            setCustomTarget(null);
          }}
        />
      )}
      {monthTarget?.row.month && (
        <MonthPay
          row={monthTarget.row}
          initial={monthTarget.row.month}
          greeting={monthTarget.greeting}
          onClose={() => setMonthTarget(null)}
          onPay={async (req) => {
            await payCustom(monthTarget.row, req);
            setMonthTarget(null);
          }}
        />
      )}
      {undoTarget && (
        <Modal
          title={`${undoTarget.employee_name}さんへのお渡しを取り消す`}
          onClose={() => setUndoTarget(null)}
          footer={
            <>
              <button className="btn btn-xl" onClick={() => setUndoTarget(null)}>
                やめる
              </button>
              <button
                className="btn btn-xl btn-danger"
                onClick={async () => {
                  try {
                    for (const p of undoTarget.payments) {
                      if (p.cash_movement_id) await api(`/api/cash/movements/${p.cash_movement_id}/void`, { method: "POST", body: { reason: "渡し済みの取り消し（渡していなかった）" } });
                    }
                    await refresh();
                    toast.show({ message: `${undoTarget.employee_name}さんのお渡しを取り消しました`, tone: "info" });
                  } catch (e) {
                    toast.show({ message: `取り消せませんでした: ${errorMessage(e)}`, tone: "error" });
                  } finally {
                    setUndoTarget(null);
                  }
                }}
              >
                取り消す
              </button>
            </>
          }
        >
          <p className="text-xl">
            {yen(undoTarget.paid_amount)} の「渡し済み」とレジの出金記録を取り消します（履歴は残ります）。実際には渡していなかった場合だけ使ってください。
          </p>
        </Modal>
      )}
    </div>
  );
}

/** お渡しにプラスする額の金額ボタン（テンキーの上） */
const ADDITION_QUICK = [1000, 3000, 5000, 10000];

/**
 * お渡しにプラスする額（会社ごと: row.payout_addition）。打った額でのお渡しの見込みをサーバーに聞く
 * （/api/staff/daily-payouts?employee=&addition=。源泉所得税・控除・端数はサーバーの計算のまま。厚生費などの % はプラス分にもかかる）。
 * row: 打った額の見込み（読み込み中・失敗のときは null）。打っていないときは元の row
 */
function useAddition(row: DailyPayout, previewBase: string | undefined, startOpen = false) {
  const enabled = Boolean(row.payout_addition && previewBase);
  const [open, setOpen] = useState(enabled && startOpen);
  const [typed, setTyped] = useState("");
  const [reason, setReason] = useState("");
  const [preview, setPreview] = useState<{ n: number; row: DailyPayout } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const n = enabled ? toInt(typed) : 0;
  useEffect(() => {
    if (n <= 0 || !previewBase) {
      setError(null);
      return;
    }
    let alive = true;
    const t = setTimeout(async () => {
      try {
        const list = await api<DailyPayoutList>(`${previewBase}&addition=${n}`);
        const r = list.rows.find((x) => x.employee_id === row.employee_id);
        if (alive && r) {
          setPreview({ n, row: r });
          setError(null);
        }
      } catch (e) {
        if (alive) setError(errorMessage(e));
      }
    }, 250);
    return () => {
      alive = false;
      clearTimeout(t);
    };
  }, [n, previewBase, row.employee_id]);
  const current = n <= 0 ? row : preview?.n === n ? preview.row : null;
  return {
    enabled, open, n, typed, reason, error, row: current,
    setOpen, setTyped, setReason,
    clear: () => {
      setTyped("");
      setReason("");
      setOpen(false);
    },
  };
}

function PayConfirm({
  row: base,
  greeting,
  plus,
  previewBase,
  onClose,
  onPay,
  onReload,
}: {
  row: DailyPayout;
  greeting?: boolean;
  /** 「＋ 金額をプラスして渡す」から開いた（最初からプラスの入力を出し、額を打つまで渡せない） */
  plus?: boolean;
  previewBase?: string;
  onClose: () => void;
  onPay: (req: PayRequest) => Promise<void>;
  onReload: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<{ message: string; changed: boolean } | null>(null);
  const add = useAddition(base, previewBase, plus);
  // プラスの見込みを読み込んでいるあいだは、直前の額のまま（「渡した」は押せない）
  const row = add.row ?? base;
  const loading = add.n > 0 && add.row === null;
  const d = useDeductionChecks(row);
  const tax = pendingDeductions(row).tax;
  const added = toInt(row.addition_amount);
  return (
    <Modal
      title={greeting ? `${row.employee_name}さん、お疲れさまでした` : plus ? `${row.employee_name}さんにプラスして渡す` : `${row.employee_name}さんに渡す`}
      wide={add.open}
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            {greeting ? "あとで渡す" : "やめる"}
          </button>
          {error?.changed ? (
            <button className="btn btn-xl btn-primary" onClick={onReload}>
              最新の金額を見る
            </button>
          ) : (
            <button
              className="btn btn-xl btn-ok"
              style={{ minWidth: 220 }}
              disabled={busy || d.payNow <= 0 || loading || Boolean(plus && add.n <= 0) || Boolean(add.n > 0 && add.error)}
              onClick={async () => {
                setBusy(true);
                setError(null);
                try {
                  await onPay({ deductions: d.checked, expected: d.net, ...(add.n > 0 ? { addition: add.n, additionReason: add.reason.trim() } : {}) });
                } catch (e) {
                  setError({ message: errorMessage(e), changed: e instanceof ApiError && e.code === "amount_changed" });
                } finally {
                  setBusy(false);
                }
              }}
            >
              {busy ? "記録中…" : "渡した"}
            </button>
          )}
        </>
      }
    >
      <div className={add.open ? "grid grid-cols-1 md:grid-cols-2 gap-4" : ""}>
        <div className="text-center space-y-2">
          <div className="text-xl">{settlementPlan(row) ? "本日のお渡し（日払い）" : "本日のお渡し"}</div>
          <div className="font-bold num" data-testid="pay-confirm-amount" style={{ fontSize: "4.5rem", lineHeight: 1, color: "var(--color-warn)", opacity: loading ? 0.4 : 1 }}>
            {yen(d.payNow)}
          </div>
          {add.open && (
            <div className="card-2 text-lg num text-left" data-testid="payout-add-sum" style={{ opacity: loading ? 0.4 : 1 }}>
              <div className="flex justify-between">
                <span>いまの未渡し（控除の前）</span>
                <span>{yen(base.remaining_gross)}</span>
              </div>
              <div className="flex justify-between">
                <span>プラス</span>
                <span>＋{yen(add.n)}</span>
              </div>
              <div className="flex justify-between font-bold">
                <span>合計（ここから控除を引く）</span>
                <span>{yen(row.remaining_gross)}</span>
              </div>
            </div>
          )}
          <div className={`${add.open ? "text-sm" : "text-lg"} num`} style={{ color: "var(--color-muted)" }}>
            勤務 {fmtWorked(row.worked_minutes, row.pay_minutes)} {yen(row.wage_amount)}
            {(row.send_rate || row.send_count > 0) && ` ＋ 送り ${row.send_count}件 ${yen(row.send_amount)}`} ＋ バック {yen(row.back_confirmed)}
            {added > 0 && ` ＋ プラス ${yen(added)}`}
            {toInt(row.settled_amount) > 0 && ` − 精算済み ${yen(row.settled_amount)}`}
            {tax > 0 && ` − 源泉所得税 ${yen(tax)}`}
            {[...d.fixed, ...d.picked].map((x) => ` − ${x.label} ${yen(x.amount)}`).join("")}
            {d.cut > 0 && ` − 端数（${d.unit}円未満） ${yen(d.cut)}`}
            {settlementPlan(row) && ` = ${yen(d.net)}`}
          </div>
          {settlementPlan(row) && (
            <div className="card-2 text-xl num" style={{ borderColor: "var(--color-accent)" }}>
              日払い＋締め払い（1日 {yen(row.daily_fixed_amount)}）。今日は <strong>{yen(d.payNow)}</strong> を渡し、
              {d.carry > 0 ? (
                <>
                  残り <strong>{yen(d.carry)}</strong> は締めで渡します。
                </>
              ) : (
                "締めに回す分はありません。"
              )}
            </div>
          )}
          <DeductionChecks options={d.options} checked={d.checked} onChange={d.setChecked} disabled={busy} />
          {d.net <= 0 && !loading && !(add.open && add.n <= 0) && (
            <p className="text-xl font-bold" style={{ color: "var(--color-danger)" }}>
              差し引くと渡す額が0円以下になります。チェックを外してください。
            </p>
          )}
          {tax > 0 && (
            <div className="text-base" style={{ color: "var(--color-muted)" }}>
              源泉所得税はお店が預かって税務署に納めます（本人に渡す額から差し引き済み）。
            </div>
          )}
          <TaxNote r={row} />
          {add.enabled && !add.open && (
            <button className="btn btn-lg w-full" data-testid="payout-add-open" onClick={() => add.setOpen(true)} disabled={busy}>
              ＋ 金額をプラスする
            </button>
          )}
          <div className={add.open ? "text-sm" : "text-base"} style={{ color: "var(--color-muted)" }}>
            レジの現金から出して手渡ししたら「渡した」を押してください。レジ締めの現金出金に自動で入ります。
          </div>
          {error && (
            <p className="text-xl font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
              {error.message}
            </p>
          )}
        </div>
        {add.open && (
          <div className="space-y-2" data-testid="payout-add">
            <div className="flex items-baseline justify-between">
              <span className="text-xl">プラスする額</span>
              <span className="font-bold num text-4xl" data-testid="payout-add-value">
                ＋{yen(add.n)}
              </span>
            </div>
            <NumberPad value={add.typed} onChange={add.setTyped} quick={ADDITION_QUICK} />
            <input
              className="input w-full"
              placeholder="理由（任意）"
              maxLength={100}
              value={add.reason}
              onChange={(e) => add.setReason(e.target.value)}
              disabled={busy}
            />
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              厚生費などの % はプラスした額にもかかります（お渡しの額は差し引いたあとの額です）。バックの調整（ボーナス）として記録されます。
            </p>
            {add.error && (
              <p className="font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
                {add.error}
              </p>
            )}
            {!plus && (
              <button className="btn btn-sm btn-ghost w-full" onClick={add.clear} disabled={busy}>
                プラスをやめる
              </button>
            )}
          </div>
        )}
      </div>
    </Modal>
  );
}

function CustomPay({ row, onClose, onPay }: { row: DailyPayout; onClose: () => void; onPay: (req: PayRequest) => Promise<void> }) {
  const d = useDeductionChecks(row);
  // 金額を打つまでは、チェックの付け外しに合わせて未渡しの全額を出しておく
  const [typed, setTyped] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const max = d.net;
  // 日払い＋締め払いの人は、打つ前の初期値を「今日渡す額（1日の日払いの額まで）」にする
  const value = typed ?? String(Math.max(settlementPlan(row) ? d.payNow : max, 0));
  const n = toInt(value);
  const tax = pendingDeductions(row).tax;
  const fixedNote = [...(tax > 0 ? [`源泉所得税 ${yen(tax)}`] : []), ...d.fixed.map((x) => `${x.label} ${yen(x.amount)}`)].join("・");
  return (
    <Modal
      title={row.payout_addition ? `${row.employee_name}さんに一部だけ渡す` : `${row.employee_name}さんに金額を変えて渡す`}
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            やめる
          </button>
          <button
            className="btn btn-xl btn-ok"
            disabled={busy || n <= 0 || n > max}
            onClick={async () => {
              setBusy(true);
              setError(null);
              try {
                await onPay({ amount: n, deductions: d.checked, expected: d.net });
              } catch (e) {
                setError(errorMessage(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? "記録中…" : `${yen(n)} 渡した`}
          </button>
        </>
      }
    >
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div className="space-y-2">
          <div className="text-lg">未渡し {yen(max)}</div>
          {fixedNote && (
            <div className="text-sm" style={{ color: "var(--color-muted)" }}>
              （{fixedNote} を差し引いた額）
            </div>
          )}
          <div className="text-5xl font-bold num text-right">{yen(n)}</div>
          {n > max && <p className="font-bold" style={{ color: "var(--color-danger)" }}>未渡しの額より多くは渡せません。{row.payout_addition && "給与を足すときは「＋ 金額をプラスして渡す」を使ってください。"}</p>}
          {n > 0 && n < max && (
            <p style={{ color: "var(--color-muted)" }}>
              {settlementPlan(row) ? `残り ${yen(max - n)} は締めで渡す額になります。` : `残り ${yen(max - n)} は未渡しとして残ります（あとで渡せます）。`}
            </p>
          )}
          <DeductionChecks options={d.options} checked={d.checked} onChange={d.setChecked} disabled={busy} />
          {d.picked.length > 0 && (
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              チェックした項目は、この支払いでその日の分をまとめて差し引きます。
            </p>
          )}
          {error && <p className="font-bold" style={{ color: "var(--color-danger)" }}>{error}</p>}
        </div>
        <NumberPad value={value} onChange={setTyped} />
      </div>
    </Modal>
  );
}

/** 金額のボタン（テンキーの上に出す。今月の残り以下のものだけ） */
const MONTH_PAY_QUICK = [5000, 10000, 20000, 30000];

/**
 * その日に額を決める日払い: 今月の残りの範囲で、渡す額を入れて渡す。
 * 金額はサーバーの計算（/api/staff/daily-payouts/custom）をそのまま出す。控除のチェックを変えたら計算し直す。
 */
function MonthPay({ row, initial, greeting, onClose, onPay }: { row: DailyPayout; initial: CustomPayMonth; greeting?: boolean; onClose: () => void; onPay: (req: CustomPayRequest) => Promise<void> }) {
  const [month, setMonth] = useState<CustomPayMonth>(initial);
  // null = チェックを触っていない（サーバーの「最初からチェック」のまま）
  const [checked, setChecked] = useState<string[] | null>(null);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<{ message: string; changed: boolean } | null>(null);
  const options = month.deduction_options.filter((o) => !o.done);
  const picked = checked ?? options.filter((o) => o.checked).map((o) => o.code);
  const max = toInt(month.available_amount);
  const n = toInt(typed);
  const pending = toInt(month.other_deduction_amount) + toInt(month.withholding_amount);
  const hasTax = toInt(month.withholding_amount) > 0;

  async function reload(codes: string[] | null) {
    setLoading(true);
    try {
      const q = `/api/staff/daily-payouts/custom?employee=${row.employee_id}` + (codes !== null ? `&deductions=${codes.join(",")}` : "");
      const d = await api<{ month: CustomPayMonth }>(q);
      setMonth(d.month);
      setError(null);
    } catch (e) {
      setError({ message: errorMessage(e), changed: false });
    } finally {
      setLoading(false);
    }
  }

  return (
    <Modal
      title={greeting ? `${row.employee_name}さん、お疲れさまでした` : `${row.employee_name}さんに日払いを渡す`}
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            {greeting ? "今日は渡さない" : "やめる"}
          </button>
          {error?.changed ? (
            <button className="btn btn-xl btn-primary" onClick={() => reload(checked)}>
              最新の金額を見る
            </button>
          ) : (
            <button
              className="btn btn-xl btn-ok"
              style={{ minWidth: 220 }}
              disabled={busy || loading || n <= 0 || n > max}
              onClick={async () => {
                setBusy(true);
                setError(null);
                try {
                  await onPay({ amount: n, deductions: checked, expectedAvailable: month.available_amount });
                } catch (e) {
                  setError({ message: errorMessage(e), changed: e instanceof ApiError && e.code === "amount_changed" });
                } finally {
                  setBusy(false);
                }
              }}
            >
              {busy ? "記録中…" : n > 0 ? `${yen(n)} 渡した` : "金額を入れてください"}
            </button>
          )}
        </>
      }
    >
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div className="space-y-2">
          <div className="card-2 text-lg num space-y-0.5">
            <div className="flex justify-between">
              <span>今月の累計（{month.worked_days}日）</span>
              <span>{yen(month.gross_amount)}</span>
            </div>
            <div className="flex justify-between">
              <span>今月渡した額</span>
              <span>−{yen(month.paid_amount)}</span>
            </div>
            {toInt(month.withheld_amount) + toInt(month.deducted_amount) > 0 && (
              <div className="flex justify-between">
                <span>控除・源泉所得税（引いた分）</span>
                <span>−{yen(toInt(month.withheld_amount) + toInt(month.deducted_amount))}</span>
              </div>
            )}
            {month.deductions.map((d) => (
              <div key={d.code} className="flex justify-between">
                <span>
                  {d.label}
                  {d.calc === "percent" && `（${Number(d.value)}%）`}
                </span>
                <span>−{yen(d.amount)}</span>
              </div>
            ))}
            {hasTax && (
              <div className="flex justify-between">
                <span>源泉所得税（全部渡すとき）</span>
                <span>−{yen(month.withholding_amount)}</span>
              </div>
            )}
            <div className="flex items-baseline justify-between pt-1 font-bold">
              <span>今月の残り</span>
              <span className="text-2xl" style={{ color: "var(--color-accent)" }}>
                {yen(max)}
              </span>
            </div>
            <div className="text-sm" style={{ color: "var(--color-muted)" }}>
              この額まで渡せます。
            </div>
          </div>
          <div className="text-lg">今日渡す額</div>
          <div className="text-5xl font-bold num text-right" style={{ color: n > max ? "var(--color-danger)" : "var(--color-warn)" }}>
            {yen(n)}
          </div>
          {n > max && <p className="font-bold" style={{ color: "var(--color-danger)" }}>今月の残りより多くは渡せません。</p>}
          {n > 0 && n < max && !hasTax && <p style={{ color: "var(--color-muted)" }}>残り {yen(max - n)} はそのまま残ります（別の日に渡すか、月末に締めて翌月に渡します）。</p>}
          {pending > 0 && (
            <p className="text-sm" style={{ color: "var(--color-muted)" }}>
              ここまでの控除は、この支払いでまとめて引きます（今月の残りは引いたあとの額です）。{hasTax && "源泉所得税は、渡す額に合わせて計算します。"}
            </p>
          )}
          <DeductionChecks
            options={options}
            checked={picked}
            onChange={(codes) => {
              setChecked(codes);
              reload(codes);
            }}
            disabled={busy || loading}
          />
          {options.length === 0 && (
            <div className="text-sm" style={{ color: "var(--color-muted)" }}>
              レジの現金から出して手渡ししたら「渡した」を押してください。レジ締めの現金出金に自動で入ります。
            </div>
          )}
          {error && (
            <p className="text-xl font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
              {error.message}
            </p>
          )}
        </div>
        <div className="space-y-2">
          <button type="button" className="btn btn-lg w-full num" disabled={busy || max <= 0} onClick={() => setTyped(String(max))}>
            残りを全部（{yen(max)}）
          </button>
          <NumberPad value={typed} onChange={setTyped} quick={MONTH_PAY_QUICK.filter((q) => q <= max)} />
        </div>
      </div>
    </Modal>
  );
}

/** 退勤のときの送り件数（ドライバー）。報酬 = 件数 × 送り 1 件の額（従業員の時給の設定） */
export function SendCountModal({ row, onClose, onConfirm }: { row: { employee_name: string; send_rate: string | null }; onClose: () => void; onConfirm: (n: number) => Promise<void> }) {
  const [n, setN] = useState(0);
  const [busy, setBusy] = useState(false);
  return (
    <Modal
      title={`${row.employee_name}さん 退勤`}
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            やめる
          </button>
          <button
            className="btn btn-xl btn-danger"
            style={{ minWidth: 220 }}
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              try {
                await onConfirm(n);
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? "記録中…" : `退勤する（送り ${n}件）`}
          </button>
        </>
      }
    >
      <div className="text-center space-y-3">
        <div className="text-xl">今日の送りは何件？</div>
        <div className="flex items-center justify-center gap-4">
          <button className="btn btn-xl" style={{ minWidth: 80 }} disabled={busy || n <= 0} onClick={() => setN(Math.max(0, n - 1))} aria-label="1件減らす">
            −
          </button>
          <div className="font-bold num" style={{ fontSize: "4rem", lineHeight: 1, minWidth: 120 }} aria-live="polite">
            {n}
          </div>
          <button className="btn btn-xl" style={{ minWidth: 80 }} disabled={busy || n >= 99} onClick={() => setN(Math.min(99, n + 1))} aria-label="1件増やす">
            ＋
          </button>
        </div>
        <div className="flex flex-wrap justify-center gap-2">
          {[0, 1, 2, 3, 4, 5, 6, 8, 10].map((k) => (
            <button key={k} className={`btn btn-lg ${n === k ? "btn-primary" : ""}`} style={{ minWidth: 64 }} disabled={busy} onClick={() => setN(k)}>
              {k}
            </button>
          ))}
        </div>
        {row.send_rate && (
          <div className="text-lg num" style={{ color: "var(--color-muted)" }}>
            送り 1件 {yen(row.send_rate)}（金額は退勤後のお渡し・支払集計に出ます）
          </div>
        )}
        <div className="text-base" style={{ color: "var(--color-muted)" }}>
          あとから「出勤・退勤」の画面の「直す」で直せます。
        </div>
      </div>
    </Modal>
  );
}
