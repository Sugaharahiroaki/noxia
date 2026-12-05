"use client";

import { useEffect, useState } from "react";
import { api, errorMessage, newIdempotencyKey } from "@/lib/api";
import { addDays, fmtMinutes } from "@/lib/format";
import { useLoad } from "@/lib/useLoad";
import { serverNow } from "@/lib/useServerClock";
import { Modal, Spinner } from "./ui";

/** 出勤・退勤の画面の勤務 1 件（時刻だけ。金額は持たない） */
export type BoardShift = {
  id: number;
  employee_id: number;
  employee_name?: string;
  business_date: string;
  /** 時刻の基準の日付（営業日の切替時刻で区切った日） */
  date: string;
  clock_in: string;
  clock_out: string | null;
  clock_in_time: string;
  clock_out_time: string | null;
  on_break: boolean;
  worked_minutes: number;
  /** ドライバーの送り件数（件数だけ。金額は持たない） */
  send_count: number;
  /** 退勤のときに送り件数を聞く人か（1 件だけ取り直したときに付く） */
  asks_send_count?: boolean;
  corrected: boolean;
  /** 前の営業日から出勤のまま（退勤の押し忘れかもしれない） */
  carried_over: boolean;
};

/** 時刻ボタンの並びと「今日」（サーバーが決める） */
export type TimeMeta = { switch_time: string; now_date: string };

const REASONS = ["押し忘れ", "押し間違い", "時間の訂正"];
const MINUTES = [0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55];
const WEEK = "日月火水木金土";
/** これより長い勤務は、時刻の選び間違いかもしれないので確かめてもらう */
const LONG_SHIFT_MINUTES = 12 * 60;

const pad = (n: number) => String(n).padStart(2, "0");
const parts = (hm: string) => hm.split(":").map(Number) as [number, number];

/** 12/1（火） */
export function fmtDay(dateStr: string): string {
  const d = new Date(`${dateStr}T12:00:00+09:00`);
  if (Number.isNaN(d.getTime())) return dateStr;
  const [, m, day] = dateStr.split("-");
  return `${Number(m)}/${Number(day)}（${WEEK[d.getUTCDay()]}）`;
}

/** 切替時刻より前の時刻は「翌 1:30」（その日付の翌日の暦日） */
export function fmtHm(hm: string | null | undefined, switchTime: string): string {
  if (!hm) return "—";
  const [h, m] = parts(hm);
  const sw = parts(switchTime)[0];
  return `${h < sw ? "翌 " : ""}${h}:${pad(m)}`;
}

function nowHm(): string {
  return new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Tokyo", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(new Date(serverNow()));
}

/** その日付の中での順番（切替時刻を 0 とした分） */
function order(hm: string, switchTime: string): number {
  const [h, m] = parts(hm);
  const [sh, sm] = parts(switchTime);
  return (h * 60 + m - (sh * 60 + sm) + 1440) % 1440;
}

/** 取り消した勤務（/api/staff/attendance-board/shifts/:id/void の結果。時刻だけ） */
export type VoidedShift = { id: number; employee_id: number; employee_name: string; business_date: string; date: string; clock_in_time: string; clock_out_time: string | null };

/**
 * 勤怠を取り消す（押し間違い・二重の出勤など、勤務そのものが無かったとき）。勤務の記録が消え、消した内容は操作履歴に残る。
 * その日の分をもうお渡ししていて払いすぎになるときは、サーバーが断る（先にお渡しを取り消す）。
 */
export function voidShift(shiftId: number, reason = "押し間違い"): Promise<VoidedShift> {
  return api<VoidedShift>(`/api/staff/attendance-board/shifts/${shiftId}/void`, { method: "POST", idempotencyKey: newIdempotencyKey(), body: { reason } });
}

/** 12/4（金） 20:30〜22:27 ／ 12/4（金） 20:45〜（勤務中） */
export function shiftSpanText(s: { date: string; clock_in_time: string; clock_out_time: string | null }, switchTime: string): string {
  return `${fmtDay(s.date)} ${fmtHm(s.clock_in_time, switchTime)}〜${s.clock_out_time ? fmtHm(s.clock_out_time, switchTime) : "（勤務中）"}`;
}

/** 取り消す前の確かめ（「戻る」と「取り消す」）。ShiftTimeDialog の中と、一覧の「取消」ボタンの両方で使う */
function VoidConfirm({ shiftId, name, span, onBack, onVoided }: { shiftId: number; name: string; span: string; onBack: () => void; onVoided: (v: VoidedShift) => void | Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  return (
    <div className="space-y-3" data-testid="shift-void-confirm">
      <div className="card-2" style={{ borderColor: "var(--color-danger)", borderWidth: 2 }}>
        <div className="text-2xl font-bold num">
          {name}さん　{span}
        </div>
        <p className="text-lg mt-1">この勤怠を取り消します。出勤していなかったことになります。</p>
        <p className="text-base mt-1" style={{ color: "var(--color-muted)" }}>
          時刻が違うだけのときは、取り消さずに「戻る」から時刻を直してください。取り消した内容は操作履歴に残ります。
        </p>
      </div>
      {err && (
        <p className="text-lg font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
          {err}
        </p>
      )}
      <div className="pt-3 border-t flex gap-3 justify-end" style={{ borderColor: "var(--color-border)" }}>
        <button type="button" className="btn btn-lg" onClick={onBack} disabled={busy}>
          戻る
        </button>
        <button
          type="button"
          className="btn btn-lg btn-danger"
          style={{ minWidth: 220 }}
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            setErr(null);
            try {
              await onVoided(await voidShift(shiftId));
            } catch (e) {
              setErr(errorMessage(e));
              setBusy(false);
            }
          }}
        >
          {busy ? "取り消し中…" : "取り消す"}
        </button>
      </div>
    </div>
  );
}

/**
 * 一覧の「取消」ボタンから開く、勤怠の取り消しの確かめ。
 * shift を渡さなければ、その勤務を読んでから出す（時刻を見てから取り消せるように）。
 */
export function ShiftVoidDialog({
  shiftId,
  shift,
  employeeName,
  meta,
  onClose,
  onVoided,
}: {
  shiftId: number;
  shift?: BoardShift;
  employeeName?: string;
  meta?: TimeMeta;
  onClose: () => void;
  onVoided: (v: VoidedShift) => void | Promise<void>;
}) {
  const metaQ = useLoad<TimeMeta>(meta ? null : "/api/staff/attendance-board?rows=0", [], { refetchOnFocus: false });
  const shiftQ = useLoad<BoardShift>(shift ? null : `/api/staff/attendance-board/shifts/${shiftId}`, [], { refetchOnFocus: false });
  const m = meta ?? metaQ.data;
  const s = shift ?? shiftQ.data;
  const error = metaQ.error || shiftQ.error;
  const name = employeeName ?? s?.employee_name ?? "";
  return (
    <Modal title={`${name}さんの勤怠を取り消す`} onClose={onClose}>
      {error ? (
        <p className="text-lg font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
          {errorMessage(error)}
        </p>
      ) : !m || !s ? (
        <Spinner />
      ) : (
        <VoidConfirm shiftId={shiftId} name={name} span={shiftSpanText(s, m.switch_time)} onBack={onClose} onVoided={onVoided} />
      )}
    </Modal>
  );
}

/** askSends: 送り件数の欄を出すか（ドライバー）。直すときに省くと、勤務の記録から決める */
type Editing = { kind: "edit"; shiftId: number; shift?: BoardShift; employeeName?: string; focus?: "in" | "out"; askSends?: boolean };
type Adding = { kind: "add"; date: string; employeeId?: number; employeeName?: string; employees?: { id: number; display_name: string }[]; askSends?: boolean };

/**
 * 勤務の時刻を直す・押し忘れを登録する。
 * 日付と「時」「分」のボタンを押すだけ（キーボードを使わない）。実際の日時はサーバーが決める。
 * onVoided を渡すと、直す画面の左下に「この勤怠を取り消す」を出す（どの画面の「直す」からでも取り消せる）。
 */
export function ShiftTimeDialog({
  target,
  meta,
  onClose,
  onSaved,
  onVoided,
}: {
  target: Editing | Adding;
  meta?: TimeMeta;
  onClose: () => void;
  onSaved: (shift: BoardShift) => void | Promise<void>;
  onVoided?: (v: VoidedShift) => void | Promise<void>;
}) {
  const metaQ = useLoad<TimeMeta>(meta ? null : "/api/staff/attendance-board?rows=0", [], { refetchOnFocus: false });
  const shiftQ = useLoad<BoardShift>(target.kind === "edit" && !target.shift ? `/api/staff/attendance-board/shifts/${target.shiftId}` : null, [], { refetchOnFocus: false });
  const m = meta ?? metaQ.data;
  const shift = target.kind === "edit" ? (target.shift ?? shiftQ.data) : null;
  const error = metaQ.error || shiftQ.error;
  const ready = !!m && (target.kind === "add" || !!shift);
  const name = target.employeeName ?? shift?.employee_name;
  // 「この勤怠を取り消す」を押したあとの確かめ（時刻の画面と入れ替える）
  const [voiding, setVoiding] = useState(false);
  const canVoid = target.kind === "edit" && !!onVoided;
  const title =
    target.kind === "edit"
      ? voiding
        ? `${name ?? ""}さんの勤怠を取り消す`
        : `${name ?? ""}さんの勤怠を直す${canVoid ? "・取り消す" : ""}`
      : name
        ? `${name}さんの勤務を登録（押し忘れ）`
        : "勤務を登録（押し忘れ）";
  return (
    <Modal title={title} onClose={onClose} wide>
      {error ? (
        <p className="text-lg font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
          {errorMessage(error)}
        </p>
      ) : !ready ? (
        <Spinner />
      ) : voiding && shift && onVoided ? (
        <VoidConfirm shiftId={shift.id} name={name ?? ""} span={shiftSpanText(shift, m!.switch_time)} onBack={() => setVoiding(false)} onVoided={onVoided} />
      ) : (
        <Form target={target} shift={shift ?? null} meta={m!} onClose={onClose} onSaved={onSaved} onVoid={canVoid ? () => setVoiding(true) : undefined} />
      )}
    </Modal>
  );
}

function Form({
  target,
  shift,
  meta,
  onClose,
  onSaved,
  onVoid,
}: {
  target: Editing | Adding;
  shift: BoardShift | null;
  meta: TimeMeta;
  onClose: () => void;
  onSaved: (shift: BoardShift) => void | Promise<void>;
  /** 「この勤怠を取り消す」を押した（確かめの画面へ） */
  onVoid?: () => void;
}) {
  const sw = meta.switch_time;
  const adding = target.kind === "add";
  const [date, setDate] = useState(shift ? shift.date : (target as Adding).date);
  const [employeeId, setEmployeeId] = useState<number | null>(adding ? ((target as Adding).employeeId ?? null) : (shift?.employee_id ?? null));
  const [inTime, setInTime] = useState(shift?.clock_in_time ?? "");
  // null = 勤務中（退勤なし）、"" = まだ選んでいない
  const [outTime, setOutTime] = useState<string | null>(shift ? shift.clock_out_time : (target as Adding).date === meta.now_date ? null : "");
  const [field, setField] = useState<"in" | "out">(target.kind === "edit" ? (target.focus ?? (shift?.clock_out ? "in" : "out")) : "in");
  const [reason, setReason] = useState(REASONS[0]);
  const [sends, setSends] = useState(shift?.send_count ?? 0);
  const showSends = (target.askSends ?? shift?.asks_send_count ?? false) || (shift?.send_count ?? 0) > 0;
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const isToday = date === meta.now_date;
  // 前の日の勤務を新しく登録するときは、退勤の時刻も要る
  const outRequired = adding && !isToday;
  useEffect(() => {
    if (outRequired && outTime === null) setOutTime("");
  }, [outRequired, outTime]);

  const value = field === "in" ? inTime : (outTime ?? "");
  const setValue = (v: string) => {
    setErr(null);
    if (field === "in") setInTime(v);
    else setOutTime(v);
  };
  const [vh, vm] = value ? parts(value) : [null, null];
  const swHour = parts(sw)[0];
  const hours = Array.from({ length: 24 }, (_, i) => (swHour + i) % 24);

  const minutes = inTime && outTime ? ((order(outTime, sw) - order(inTime, sw) + 1440) % 1440 || 1440) : null;
  const same = !!inTime && !!outTime && inTime === outTime;
  // いまより先の時刻（見込み）も入れられる。レジを締める前に、退勤の見込みの時刻を入れておけるようにするため
  const nowOrder = order(nowHm(), sw);
  const ahead = (hm: string | null) => isToday && !!hm && order(hm, sw) > nowOrder;
  // 案内は時刻の箱の中に出す（下に足すと、iPad 横で「保存する」が画面の外に出るため）
  const inAhead = ahead(inTime) ? "いまより先の時刻（見込み）です" : undefined;
  const outAhead = ahead(outTime) ? `いまより先の時刻（見込み）。${fmtHm(outTime, sw)} まで出勤は押せません` : undefined;
  // 直すときは、どこかを変えるまで保存できない（開いてそのまま保存して、直した履歴だけが増えないように）
  const changed = !shift || date !== shift.date || inTime !== shift.clock_in_time || outTime !== shift.clock_out_time || sends !== shift.send_count;
  const canSave = !busy && !!inTime && outTime !== "" && !same && changed && (!adding || employeeId !== null);

  async function save() {
    setBusy(true);
    setErr(null);
    try {
      const body = { date, clock_in_time: inTime, clock_out_time: outTime ?? "", reason, ...(showSends ? { send_count: sends } : {}) };
      const saved = adding
        ? await api<BoardShift>("/api/staff/attendance-board/shifts", { method: "POST", idempotencyKey: newIdempotencyKey(), body: { ...body, employee_id: employeeId } })
        : await api<BoardShift>(`/api/staff/attendance-board/shifts/${shift!.id}/times`, { method: "POST", idempotencyKey: newIdempotencyKey(), body });
      await onSaved(saved);
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const box = (which: "in" | "out", label: string, text: string, sub?: string, note?: string) => (
    <button
      type="button"
      className="card-2 text-left flex-1"
      style={field === which ? { borderColor: "var(--color-accent)", borderWidth: 3 } : { opacity: 0.75 }}
      onClick={() => setField(which)}
      aria-pressed={field === which}
    >
      <div className="text-base" style={{ color: "var(--color-muted)" }}>
        {label}
        {field === which && <span className="ml-2 font-semibold" style={{ color: "var(--color-accent)" }}>← いま選んでいる方</span>}
      </div>
      <div className="font-bold num" style={{ fontSize: "2.2rem", lineHeight: 1.15 }}>
        {text}
      </div>
      {sub && (
        <div className="text-sm" style={{ color: "var(--color-muted)" }}>
          {sub}
        </div>
      )}
      {note && (
        <div className="text-sm font-semibold" style={{ color: "var(--color-warn)" }} data-testid={which === "out" ? "shift-ahead-note" : "shift-ahead-in-note"}>
          ⏱ {note}
        </div>
      )}
    </button>
  );

  return (
    <div className="space-y-3">
      {adding && !(target as Adding).employeeId && (
        <select className="input" value={employeeId ?? ""} onChange={(e) => setEmployeeId(e.target.value ? Number(e.target.value) : null)} aria-label="従業員">
          <option value="">従業員を選ぶ</option>
          {((target as Adding).employees ?? []).map((e) => (
            <option key={e.id} value={e.id}>
              {e.display_name}
            </option>
          ))}
        </select>
      )}

      <div className="flex items-center gap-2">
        <button type="button" className="btn" onClick={() => setDate(addDays(date, -1))} disabled={busy} aria-label="前の日">
          ◀ 前の日
        </button>
        <div className="flex-1 text-center text-2xl font-bold num">
          {fmtDay(date)}
          <span className="text-base font-normal ml-2" style={{ color: isToday ? "var(--color-ok)" : "var(--color-warn)" }}>
            {isToday ? "今日" : "前の日の分"}
          </span>
        </div>
        <button type="button" className="btn" onClick={() => setDate(addDays(date, 1))} disabled={busy || date >= meta.now_date} aria-label="次の日">
          次の日 ▶
        </button>
      </div>

      <div className="flex gap-2">
        {box("in", "出勤", inTime ? fmtHm(inTime, sw) : "時刻を選ぶ", undefined, inAhead)}
        {box(
          "out",
          "退勤",
          outTime === null ? "勤務中" : outTime ? fmtHm(outTime, sw) : "時刻を選ぶ",
          outTime === null ? "退勤はまだ（下で時刻を選ぶと退勤済みにします）" : undefined,
          outAhead,
        )}
      </div>

      <div className="space-y-1.5" role="group" aria-label={field === "in" ? "出勤の時刻" : "退勤の時刻"}>
        <div className="grid gap-1.5" style={{ gridTemplateColumns: "repeat(12, minmax(0, 1fr))" }}>
          {hours.map((h) => (
            <button
              key={h}
              type="button"
              className={`btn num flex-col ${vh === h ? "btn-primary" : ""}`}
              style={{ padding: 0, minHeight: 54, gap: 0, lineHeight: 1.05 }}
              disabled={busy}
              onClick={() => setValue(`${pad(h)}:${pad(vm ?? 0)}`)}
              aria-pressed={vh === h}
              aria-label={`${h < swHour ? "翌" : ""}${h}時`}
            >
              {h < swHour && <span className="text-xs font-normal">翌</span>}
              <span className="text-xl">{h}時</span>
            </button>
          ))}
        </div>
        <div className="grid gap-1.5" style={{ gridTemplateColumns: "repeat(12, minmax(0, 1fr))" }}>
          {MINUTES.map((mm) => (
            <button
              key={mm}
              type="button"
              className={`btn num ${vm === mm ? "btn-primary" : ""}`}
              style={{ padding: 0, minHeight: 50 }}
              disabled={busy || vh === null}
              onClick={() => setValue(`${pad(vh ?? 0)}:${pad(mm)}`)}
              aria-pressed={vm === mm}
              aria-label={`${mm}分`}
            >
              <span className="text-lg">{pad(mm)}分</span>
            </button>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className="btn btn-sm" disabled={busy || vh === null} onClick={() => setValue(shiftMinute(value, -1))}>
            −1分
          </button>
          <button type="button" className="btn btn-sm" disabled={busy || vh === null} onClick={() => setValue(shiftMinute(value, 1))}>
            ＋1分
          </button>
          {isToday && (
            <button type="button" className="btn btn-sm" disabled={busy} onClick={() => setValue(nowHm())}>
              いまの時刻
            </button>
          )}
          {field === "out" && !outRequired && outTime !== null && (
            <button
              type="button"
              className="btn btn-sm"
              disabled={busy}
              onClick={() => {
                setErr(null);
                setOutTime(null);
              }}
            >
              退勤を消す（勤務中に戻す）
            </button>
          )}
          <span className="ml-auto text-lg num" style={{ color: minutes !== null && minutes > LONG_SHIFT_MINUTES ? "var(--color-warn)" : "var(--color-muted)" }}>
            {same
              ? "出勤と退勤が同じ時刻です"
              : minutes !== null
                ? `${fmtHm(inTime, sw)} 〜 ${fmtHm(outTime, sw)}（${fmtMinutes(minutes)}）${minutes > LONG_SHIFT_MINUTES ? " ⚠ 長い勤務です。時刻を確かめてください" : ""}`
                : ""}
          </span>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2" role="group" aria-label="理由">
        <span style={{ color: "var(--color-muted)" }}>理由</span>
        {REASONS.map((r) => (
          <button key={r} type="button" className={`btn btn-sm ${reason === r ? "btn-primary" : ""}`} disabled={busy} onClick={() => setReason(r)} aria-pressed={reason === r}>
            {r}
          </button>
        ))}
        <span className="text-sm" style={{ color: "var(--color-muted)" }}>
          （履歴に残ります）
        </span>
        {showSends && (
          <span className="ml-auto flex items-center gap-2" role="group" aria-label="送り件数">
            <span style={{ color: "var(--color-muted)" }}>送り</span>
            <button type="button" className="btn btn-sm" style={{ minWidth: 52 }} disabled={busy || sends <= 0} onClick={() => setSends(sends - 1)} aria-label="送りを 1 件減らす">
              −
            </button>
            <strong className="text-2xl num text-center" style={{ minWidth: 64 }} aria-live="polite">
              {sends}件
            </strong>
            <button type="button" className="btn btn-sm" style={{ minWidth: 52 }} disabled={busy || sends >= 99} onClick={() => setSends(sends + 1)} aria-label="送りを 1 件増やす">
              ＋
            </button>
          </span>
        )}
      </div>

      {err && (
        <p className="text-lg font-bold" role="alert" style={{ color: "var(--color-danger)" }}>
          {err}
        </p>
      )}

      <div className="pt-3 border-t flex flex-wrap gap-3 justify-end" style={{ borderColor: "var(--color-border)" }}>
        {onVoid && (
          <button type="button" className="btn btn-lg mr-auto" style={{ color: "var(--color-danger)", borderColor: "var(--color-danger)" }} onClick={onVoid} disabled={busy}>
            この勤怠を取り消す
          </button>
        )}
        <button type="button" className="btn btn-lg" onClick={onClose} disabled={busy}>
          やめる
        </button>
        <button type="button" className="btn btn-lg btn-ok" style={{ minWidth: 220 }} disabled={!canSave} onClick={save}>
          {busy ? "保存中…" : adding ? "登録する" : "保存する"}
        </button>
      </div>
    </div>
  );
}

function shiftMinute(hm: string, delta: number): string {
  const [h, m] = parts(hm);
  const t = (h * 60 + m + delta + 1440) % 1440;
  return `${pad(Math.floor(t / 60))}:${pad(t % 60)}`;
}
