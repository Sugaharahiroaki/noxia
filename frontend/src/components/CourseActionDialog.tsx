"use client";

import { Tx } from "@/lib/terms";
import { useEffect, useState } from "react";
import { api, errorMessage, newIdempotencyKey } from "@/lib/api";
import { fmtTime, yen } from "@/lib/format";
import type { Visit } from "@/lib/types";
import { Modal, Spinner } from "./ui";

export type CourseActionKind = "extend" | "unlimited";
export type CourseActionResult = { visit: Visit & { created_line_id?: number }; kind: CourseActionKind; amount: string; toEnd: string | null };

type ExtendPreview = {
  amount: string; unit_price: string; minutes: number; from_planned_end_at: string; to_planned_end_at: string;
  guest_count: number; max_guest_count: number; can_choose_count: boolean; table_name: string; label: string;
};
type UnlimitedPreview = { amount: string; label: string; target_course: string };

/**
 * 延長する人数（2 人のうち 1 人だけ延長など）。退店を押さなくても、ここで人数を減らせば延長料金はその人数ぶんになる。
 * 金額は画面で計算しない（人数を変えたら、呼び出し側がサーバーに聞き直す）。
 */
export function ExtendCountStepper({ count, max, busy, onChange }: { count: number; max: number; busy: boolean; onChange: (n: number) => void }) {
  return (
    <div className="flex items-center justify-center gap-3" role="group" aria-label="延長する人数">
      <span className="text-lg font-bold">延長する人数</span>
      <button className="btn btn-lg btn-minus" style={{ minWidth: 64 }} disabled={busy || count <= 1} onClick={() => onChange(count - 1)} aria-label="延長する人数を減らす">
        −
      </button>
      <span className="text-4xl font-bold num" style={{ minWidth: 84 }} data-testid="extend-count">
        {count}名
      </span>
      <button className="btn btn-lg btn-plus" style={{ minWidth: 64 }} disabled={busy || count >= max} onClick={() => onChange(count + 1)} aria-label="延長する人数を増やす">
        ＋
      </button>
      <span style={{ color: "var(--color-muted)" }}>在席 {max}名</span>
    </div>
  );
}

/**
 * 延長・無制限変更の確認ダイアログ。料金と終了時刻をサーバーから取得して表示し、
 * スタッフが「確定」を押したときだけ反映する（自動課金しない）。
 * 延長は optionId（延長の候補の ID）を渡すとその候補で、省くとセットに保存した延長（従来の 1 種類）で延長する。
 */
export function CourseActionDialog({
  visitId,
  entryId,
  kind,
  optionId = null,
  title,
  onClose,
  onDone,
}: {
  visitId: number;
  entryId: number;
  kind: CourseActionKind;
  optionId?: number | null;
  title: string;
  onClose: () => void;
  onDone: (r: CourseActionResult) => void;
}) {
  const [ext, setExt] = useState<ExtendPreview | null>(null);
  const [unl, setUnl] = useState<UnlimitedPreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [idem, setIdem] = useState(() => newIdempotencyKey());
  // 延長する人数（null = サーバーの既定: 前の延長と同じ人数・初めては在席の全員）
  const [count, setCount] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const withOption = kind === "extend" && optionId !== null;

  useEffect(() => {
    const q = [withOption ? `option_id=${optionId}` : "", kind === "extend" && count !== null ? `guest_count=${count}` : ""].filter(Boolean).join("&");
    const path = `/api/visits/${visitId}/course-entries/${entryId}/${kind === "extend" ? "extend-preview" : "unlimited-preview"}${q ? `?${q}` : ""}`;
    setLoading(true);
    api<ExtendPreview | UnlimitedPreview>(path)
      .then((d) => (kind === "extend" ? setExt(d as ExtendPreview) : setUnl(d as UnlimitedPreview)))
      .catch((e) => setError(errorMessage(e)))
      .finally(() => setLoading(false));
  }, [visitId, entryId, kind, optionId, withOption, count]);

  async function confirm() {
    setBusy(true);
    setError(null);
    try {
      const path = `/api/visits/${visitId}/course-entries/${entryId}/${kind === "extend" ? "extend" : "change-unlimited"}`;
      // 延長の人数は、確認画面に出ている人数（サーバーが在席人数の範囲か確かめる）
      const body = { ...(withOption ? { option_id: optionId } : {}), ...(kind === "extend" && ext ? { guest_count: ext.guest_count } : {}) };
      const v = await api<Visit & { created_line_id?: number }>(path, { method: "POST", body, idempotencyKey: idem });
      onDone({ visit: v, kind, amount: kind === "extend" ? ext!.amount : unl!.amount, toEnd: kind === "extend" ? ext!.to_planned_end_at : null });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const ready = kind === "extend" ? !!ext : !!unl;

  return (
    <Modal
      title={title}
      onClose={busy ? undefined : onClose}
      footer={
        <>
          <button className="btn btn-xl" onClick={onClose} disabled={busy}>
            やめる
          </button>
          <button className="btn btn-xl btn-primary" onClick={confirm} disabled={!ready || busy || loading}>
            {busy ? "処理中…" : kind === "extend" ? <Tx>延長する</Tx> : "無制限にする"}
          </button>
        </>
      }
    >
      {error && (
        <p className="text-lg font-bold mb-3" role="alert" style={{ color: "var(--color-danger)" }}>
          {error}
        </p>
      )}
      {!ready && !error && <Spinner label="料金を確認中…" />}
      {kind === "extend" && ext && (
        <div className="space-y-3 text-center">
          <div className="text-2xl font-bold">
            {ext.table_name} {ext.label || `${ext.guest_count}名`}
          </div>
          <div className="text-xl num">
            終了 {fmtTime(ext.from_planned_end_at)} → <strong className="text-4xl">{fmtTime(ext.to_planned_end_at)}</strong>
          </div>
          <div className="text-5xl font-bold num" style={{ color: "var(--color-warn)" }}>
            ＋{yen(ext.amount)}
          </div>
          {ext.can_choose_count && (
            <ExtendCountStepper
              count={ext.guest_count}
              max={ext.max_guest_count}
              busy={busy || loading}
              onChange={(n) => {
                setIdem(newIdempotencyKey());
                setCount(n);
              }}
            />
          )}
          <div style={{ color: "var(--color-muted)" }}>
            {ext.can_choose_count ? `${yen(ext.unit_price)} × ${ext.guest_count}名 ・ ` : ""}
            {ext.minutes}分<Tx>延長（元の終了予定時刻から加算）</Tx>
          </div>
        </div>
      )}
      {kind === "unlimited" && unl && (
        <div className="space-y-3 text-center">
          <div className="text-2xl font-bold">「{unl.target_course}」へ変更</div>
          <div className="text-5xl font-bold num" style={{ color: "var(--color-warn)" }}>
            ＋{yen(unl.amount)}
          </div>
          <div style={{ color: "var(--color-muted)" }}>{unl.label}。変更後は時間のお知らせが出なくなります。</div>
        </div>
      )}
    </Modal>
  );
}
