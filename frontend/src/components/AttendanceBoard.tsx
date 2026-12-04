"use client";

import { useEffect, useState } from "react";
import { api, errorMessage, newIdempotencyKey } from "@/lib/api";
import { addDays, EMPLOYEE_ROLE_LABELS, fmtMinutes } from "@/lib/format";
import { fmtElapsed } from "@/lib/pos";
import { useLoad } from "@/lib/useLoad";
import { syncServerClock, useNow } from "@/lib/useServerClock";
import { SendCountModal } from "./DailyPayouts";
import { fmtDay, fmtHm, ShiftTimeDialog, voidShift, type BoardShift, type TimeMeta } from "./ShiftTimeDialog";
import { useToast } from "./Toast";
import { ErrorBox, Spinner } from "./ui";

type BoardRow = {
  employee_id: number;
  employee_name: string;
  role: string;
  status: "working" | "on_break" | "left" | "off";
  open_shift_id: number | null;
  /** 出勤・押し忘れの登録ができる人か。役割がオーナーの人は false（一覧に出るのは、役割を変える前の勤務が残っているときだけ） */
  can_clock_in: boolean;
  /** 退勤のときに送り件数を聞く人（ドライバー）。送り 1 件の額は、この画面には来ない */
  asks_send_count: boolean;
  shifts: BoardShift[];
  /** 同じ会社の別の店舗で出勤中（この店舗では出勤を押せない） */
  other_store: string | null;
};
type Board = TimeMeta & {
  business_date: string;
  date: string;
  is_today: boolean;
  entry_date: string;
  server_now: string;
  rows: BoardRow[];
  totals: { working: number; left: number; off: number };
  can_manage: boolean;
  own_employee_id: number | null;
  message?: string;
};
type DialogTarget = Parameters<typeof ShiftTimeDialog>[0]["target"];

const pillStyle = { fontSize: "1.05rem", padding: "6px 12px" } as const;

/**
 * 出勤・退勤を押すだけの一覧（タブレットの「出勤・退勤」）。
 * 出すのは「いま出勤中か・退勤したか」と時刻だけ。時給・バック・お渡し額は出さない（それは「給与・支払い」）。
 * ほかの人の勤怠を操作できる人は、日付を戻して前の日の勤務を直したり、押し忘れを登録したりできる。
 */
export function AttendanceBoard() {
  const [day, setDay] = useState<string | null>(null);   // null = 今日（いまの営業日）
  const q = useLoad<Board>(`/api/staff/attendance-board${day ? `?date=${day}` : ""}`, [], { intervalMs: 30000 });
  const toast = useToast();
  const now = useNow(15000);
  const [busy, setBusy] = useState<number | null>(null);
  const [err, setErr] = useState<unknown>(null);
  const [dialog, openDialog] = useState<DialogTarget | null>(null);
  const [sendTarget, openSendTarget] = useState<{ row: BoardRow; shift: BoardShift } | null>(null);
  // 画面を開くときは、直前の通知（「退勤しました」など）を消す。通知が下のボタンに重ならないように
  const setDialog = (t: DialogTarget | null) => {
    if (t) toast.hide();
    openDialog(t);
  };
  const setSendTarget = (t: { row: BoardRow; shift: BoardShift } | null) => {
    if (t) toast.hide();
    openSendTarget(t);
  };

  const data = q.data;
  useEffect(() => {
    if (data) syncServerClock(data.server_now);
  }, [data]);

  async function run<T>(row: BoardRow, action: () => Promise<T>, done?: (result: T) => void) {
    setBusy(row.employee_id);
    setErr(null);
    try {
      const result = await action();
      await q.reload();
      done?.(result);
    } catch (e) {
      setErr(e);
      await q.reload();
    } finally {
      setBusy(null);
    }
  }

  const clockIn = (row: BoardRow) =>
    run(
      row,
      () => api<{ id: number }>("/api/staff/shifts/clock-in", { method: "POST", idempotencyKey: newIdempotencyKey(), body: { employee_id: row.employee_id } }),
      (shift) =>
        toast.show({
          message: `${row.employee_name}さん 出勤しました`,
          // 押し間違えたとき（別の人を押した など）は、その場で出勤を取り消せる（ほかの人の勤怠を直せる人だけ）
          action: data?.can_manage
            ? {
                label: "取り消す",
                onClick: async () => {
                  try {
                    await voidShift(shift.id, "出勤の押し間違い");
                    await q.reload();
                    toast.show({ message: `${row.employee_name}さんの出勤を取り消しました`, tone: "info" });
                  } catch (e) {
                    toast.show({ message: `取り消せませんでした: ${errorMessage(e)}`, tone: "error" });
                  }
                },
              }
            : undefined,
        }),
    );

  const clockOut = (row: BoardRow, shift: BoardShift, sendCount?: number) =>
    run(
      row,
      () => api(`/api/staff/shifts/${shift.id}/clock-out`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: sendCount !== undefined ? { send_count: sendCount } : {} }),
      () =>
        toast.show({
          message: `${row.employee_name}さん 退勤しました${sendCount !== undefined ? `（送り ${sendCount}件）` : ""}`,
          // 押し間違えたときは、勤務中に戻せる（ほかの人の勤怠を直せる人だけ）
          action: data?.can_manage
            ? {
                label: "取り消す",
                onClick: async () => {
                  try {
                    await api(`/api/staff/attendance-board/shifts/${shift.id}/times`, {
                      method: "POST",
                      idempotencyKey: newIdempotencyKey(),
                      body: { date: shift.date, clock_in_time: shift.clock_in_time, clock_out_time: "", reason: "退勤の押し間違い" },
                    });
                    await q.reload();
                    toast.show({ message: `${row.employee_name}さんを勤務中に戻しました`, tone: "info" });
                  } catch (e) {
                    toast.show({ message: `取り消せませんでした: ${errorMessage(e)}`, tone: "error" });
                  }
                },
              }
            : undefined,
        }),
    );

  const toggleBreak = (row: BoardRow, shift: BoardShift) =>
    run(
      row,
      () => api(`/api/staff/shifts/${shift.id}/break`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { action: shift.on_break ? "end" : "start" } }),
      () => toast.show({ message: `${row.employee_name}さん ${shift.on_break ? "休憩終了" : "休憩開始"}`, tone: "info" }),
    );

  if (q.loading && !data) return <Spinner label="出勤の状況を読み込み中…" />;
  if (!data) return <ErrorBox error={q.error} onRetry={() => q.reload(false)} />;

  const sw = data.switch_time;
  const meta: TimeMeta = { switch_time: sw, now_date: data.now_date };
  const manage = data.can_manage;
  // 前の日の一覧は、勤務のあった人を先に出す（今日は押す場所が動かないよう、いつも同じ並び）
  const rows = data.is_today ? data.rows : [...data.rows].sort((a, b) => Number(b.shifts.length > 0) - Number(a.shifts.length > 0));
  const span = (s: BoardShift) => `${fmtHm(s.clock_in_time, sw)}〜${s.clock_out_time ? fmtHm(s.clock_out_time, sw) : ""}`;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        {manage && (
          <button className="btn" onClick={() => setDay(addDays(data.date, -1))} aria-label="前の日">
            ◀ 前の日
          </button>
        )}
        <div className="text-2xl font-bold num px-1">
          {fmtDay(data.date)}
          <span className="text-base font-normal ml-2" style={{ color: data.is_today ? "var(--color-ok)" : "var(--color-warn)" }}>
            {data.is_today ? "今日の営業日" : "前の日（時刻の直し・登録だけ）"}
          </span>
        </div>
        {manage && !data.is_today && (
          <>
            <button className="btn" onClick={() => setDay(addDays(data.date, 1) >= data.business_date ? null : addDays(data.date, 1))} aria-label="次の日">
              次の日 ▶
            </button>
            <button className="btn btn-primary" onClick={() => setDay(null)}>
              今日に戻る
            </button>
          </>
        )}
        <div className="ml-auto flex flex-wrap gap-2" style={manage ? undefined : { display: "none" }}>
          {data.is_today && (
            <span className="badge badge-ok" style={pillStyle}>
              出勤中 <strong className="num ml-1">{data.totals.working}名</strong>
            </span>
          )}
          <span className="badge" style={pillStyle}>
            {data.is_today ? "退勤済み" : "勤務あり"} <strong className="num ml-1">{data.totals.left}名</strong>
          </span>
        </div>
      </div>

      <ErrorBox error={q.error || err} onRetry={() => q.reload(false)} />
      {data.message && (
        <p className="card text-lg" style={{ color: "var(--color-muted)" }}>
          {data.message}
        </p>
      )}
      {rows.length === 0 && !data.message && (
        <p className="text-lg" style={{ color: "var(--color-muted)" }}>
          この店舗に配属されている従業員がいません。
        </p>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-3">
        {rows.map((r) => {
          const open = r.shifts.find((s) => s.id === r.open_shift_id) ?? null;
          const working = data.is_today && open !== null;
          const closed = r.shifts.filter((s) => s.clock_out);
          const stale = working && open.carried_over;
          const waiting = busy !== null;
          return (
            <div
              key={r.employee_id}
              className="card flex flex-col gap-2"
              style={stale ? { borderColor: "var(--color-warn)", borderWidth: 2 } : working ? { borderColor: "var(--color-ok)", borderWidth: 2 } : undefined}
              data-employee={r.employee_name}
            >
              <div className="flex items-baseline justify-between gap-2">
                <div className="text-2xl font-bold break-all">{r.employee_name}</div>
                <span className="text-sm whitespace-nowrap" style={{ color: "var(--color-muted)" }}>
                  {EMPLOYEE_ROLE_LABELS[r.role] ?? ""}
                </span>
              </div>

              {/* いまの状態（金額は出さない） */}
              {working ? (
                <div className="text-lg num" style={{ color: stale ? "var(--color-warn)" : "var(--color-ok)" }}>
                  {stale ? (
                    <strong>
                      {fmtDay(open.date)} {fmtHm(open.clock_in_time, sw)} から出勤のまま
                    </strong>
                  ) : (
                    <>
                      <strong>{open.on_break ? "休憩中" : "出勤中"}</strong> {fmtHm(open.clock_in_time, sw)} から（{fmtElapsed(open.clock_in, now)}）
                    </>
                  )}
                </div>
              ) : (
                <div className="text-lg" style={{ color: "var(--color-muted)" }}>
                  {r.other_store ? `${r.other_store} で出勤中` : closed.length > 0 ? (data.is_today ? "退勤済み" : "") : data.is_today ? "未出勤" : "勤務なし"}
                </div>
              )}

              {/* その日の勤務（時刻だけ） */}
              {r.shifts
                .filter((s) => !(working && s.id === open.id))
                .map((s) => (
                  <div key={s.id} className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 num">
                    <span>
                      <span className="text-xl font-semibold whitespace-nowrap">{span(s)}</span>
                      <span className="block text-sm" style={{ color: "var(--color-muted)" }}>
                        {s.clock_out ? fmtMinutes(s.worked_minutes) : <span className="badge badge-warn">退勤なし</span>}
                        {(r.asks_send_count || s.send_count > 0) && ` ・ 送り ${s.send_count}件`}
                        {s.corrected && " ・ 直し済み"}
                      </span>
                    </span>
                    {manage && (
                      <button className="btn btn-sm whitespace-nowrap shrink-0" disabled={waiting} onClick={() => setDialog({ kind: "edit", shiftId: s.id, shift: s, employeeName: r.employee_name, focus: s.clock_out ? "in" : "out", askSends: r.asks_send_count })}>
                        直す・取消
                      </button>
                    )}
                  </div>
                ))}

              <div className="mt-auto space-y-2">
                {/* 出勤（今日だけ） */}
                {data.is_today && !working && r.can_clock_in && (
                  <button className={`btn w-full ${closed.length > 0 ? "btn-lg" : "btn-xl btn-ok"}`} disabled={waiting || !!r.other_store} onClick={() => clockIn(r)}>
                    {busy === r.employee_id ? "記録中…" : closed.length > 0 ? "もう一度 出勤" : "出勤"}
                  </button>
                )}

                {/* 退勤・休憩 */}
                {working && stale && manage && (
                  <button className="btn btn-lg btn-warn w-full" style={{ minHeight: 84 }} disabled={waiting} onClick={() => setDialog({ kind: "edit", shiftId: open.id, shift: open, employeeName: r.employee_name, focus: "out", askSends: r.asks_send_count })}>
                    退勤時刻を入れる
                  </button>
                )}
                {working && (
                  <button
                    className={`btn w-full ${stale && manage ? "" : "btn-xl btn-danger"}`}
                    disabled={waiting}
                    onClick={() => (r.asks_send_count ? setSendTarget({ row: r, shift: open }) : clockOut(r, open))}
                  >
                    {busy === r.employee_id ? "記録中…" : stale ? "いま退勤にする" : "退勤"}
                  </button>
                )}
                {working && !stale && (
                  <div className="grid grid-cols-2 gap-2">
                    <button className="btn btn-sm" disabled={waiting} onClick={() => toggleBreak(r, open)}>
                      {open.on_break ? "休憩終了" : "休憩開始"}
                    </button>
                    {manage ? (
                      <button className="btn btn-sm btn-ghost" disabled={waiting} onClick={() => setDialog({ kind: "edit", shiftId: open.id, shift: open, employeeName: r.employee_name, focus: "in", askSends: r.asks_send_count })}>
                        直す・取消
                      </button>
                    ) : (
                      <span />
                    )}
                  </div>
                )}

                {/* 押し忘れの登録 */}
                {manage && !working && !r.other_store && r.can_clock_in && (
                  <button
                    className="btn btn-sm btn-ghost w-full"
                    disabled={waiting}
                    onClick={() => setDialog({ kind: "add", date: data.entry_date, employeeId: r.employee_id, employeeName: r.employee_name, askSends: r.asks_send_count })}
                  >
                    {data.is_today ? "押し忘れを登録" : "＋ 勤務を登録"}
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {dialog && (
        <ShiftTimeDialog
          target={dialog}
          meta={meta}
          onClose={() => setDialog(null)}
          onSaved={async () => {
            const name = dialog.employeeName;
            const added = dialog.kind === "add";
            setDialog(null);
            await q.reload();
            toast.show({ message: `${name ?? ""}さんの${added ? "勤務を登録しました" : "勤怠を直しました"}` });
          }}
          onVoided={async (v) => {
            setDialog(null);
            await q.reload();
            toast.show({ message: `${v.employee_name}さんの勤怠を取り消しました`, tone: "info" });
          }}
        />
      )}
      {sendTarget && (
        <SendCountModal
          row={{ employee_name: sendTarget.row.employee_name, send_rate: null }}
          onClose={() => setSendTarget(null)}
          onConfirm={async (n) => {
            const t = sendTarget;
            setSendTarget(null);
            await clockOut(t.row, t.shift, n);
          }}
        />
      )}
    </div>
  );
}
