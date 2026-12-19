"use client";

import { Tx, useTx } from "@/lib/terms";
import { useEffect, useMemo, useRef, useState } from "react";
import { api, errorMessage, newIdempotencyKey } from "@/lib/api";
import { fmtTime, yen } from "@/lib/format";
import type { ExtendOption, Visit } from "@/lib/types";
import { pickMinuteValues, pickPriceValues, SwipePicker } from "./SwipePicker";
import { Modal, Spinner } from "./ui";

export type CourseActionKind = "extend" | "unlimited";
export type CourseActionResult = { visit: Visit & { created_line_id?: number }; kind: CourseActionKind; amount: string; toEnd: string | null; minutes: number | null };

type UnlimitedPreview = { amount: string; label: string; target_course: string };
/** 延長で選んでいる人数・時間・単価（null = サーバーの既定: 人数は前の延長と同じ・時間と単価は候補のまま） */
type ExtendWant = { count: number | null; minutes: number | null; price: number | null };

/** 延長の文言: 60 分の倍数は「1時間延長」、それ以外は「30分延長」 */
export function extendLabel(minutes: number): string {
  return minutes > 0 && minutes % 60 === 0 ? `${minutes / 60}時間延長` : `${minutes}分延長`;
}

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
 * 延長の時間と料金を横にスワイプして選ぶ（入店画面のセットの時間・料金と同じダイヤル）。最初は押した延長の候補の値。
 * 刻みは入店時と同じ店舗設定。値はそのままサーバーに送り、金額（単価 × 人数）と終了予定はサーバーが計算する。
 */
function ExtendTermsPicker({ ext, minutes, price, onChange }: { ext: ExtendOption; minutes: number; price: number; onChange: (minutes: number, price: number) => void }) {
  const baseMinutes = ext.base_minutes;
  const basePrice = Number(ext.base_unit_price);
  const minuteValues = useMemo(() => pickMinuteValues(baseMinutes, ext.minutes_step, minutes, false), [baseMinutes, ext.minutes_step, minutes]);
  const priceValues = useMemo(() => pickPriceValues(basePrice, ext.price_step, price), [basePrice, ext.price_step, price]);
  return (
    <div className="grid grid-cols-2 gap-3 text-left" aria-label="延長の時間と料金">
      <div>
        <div className="label text-base">
          <Tx>延長の時間</Tx>
        </div>
        <SwipePicker label="延長の時間" testId="pick-extend-minutes" values={minuteValues} value={minutes} onChange={(m) => onChange(m, price)} format={(m) => `${m}分`} />
      </div>
      <div>
        <div className="label text-base">料金{ext.per_person ? "（1人）" : "（1組）"}</div>
        <SwipePicker label="延長の料金" testId="pick-extend-price" values={priceValues} value={price} onChange={(p) => onChange(minutes, p)} format={(p) => yen(p)} />
      </div>
    </div>
  );
}

/**
 * 延長・無制限変更の確認ダイアログ。料金と終了時刻をサーバーから取得して表示し、
 * スタッフが「確定」を押したときだけ反映する（自動課金しない）。
 * 延長は optionId（延長の候補の ID）を渡すとその候補で、省くとセットに保存した延長（従来の 1 種類）で延長する。
 * 延長の時間・料金は、入店時と同じダイヤルでその場で変えられる（金額はサーバーに聞き直す）。
 * initial = 卓詳細などで読み込み済みの候補の見込み（サーバーに聞き直すまでのあいだ表示する。確定は聞き直したあと）。
 */
export function CourseActionDialog({
  visitId,
  entryId,
  kind,
  optionId = null,
  initial = null,
  title,
  onClose,
  onDone,
}: {
  visitId: number;
  entryId: number;
  kind: CourseActionKind;
  optionId?: number | null;
  initial?: ExtendOption | null;
  title: string;
  onClose: () => void;
  onDone: (r: CourseActionResult) => void;
}) {
  const [ext, setExt] = useState<ExtendOption | null>(kind === "extend" ? initial : null);
  const [unl, setUnl] = useState<UnlimitedPreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [idem, setIdem] = useState(() => newIdempotencyKey());
  const [want, setWant] = useState<ExtendWant>({ count: null, minutes: null, price: null });
  // 最初の見込みを聞き直すまでは押せない
  const [loading, setLoading] = useState(true);
  // いちばん新しい見込みをサーバーから受け取れたか（読み込み済みの initial や、聞き直しに失敗した古い見込みでは確定させない）
  const [fresh, setFresh] = useState(false);
  const seq = useRef(0);
  const tx = useTx();
  const withOption = kind === "extend" && optionId !== null;

  useEffect(() => {
    const q = [
      withOption ? `option_id=${optionId}` : "",
      kind === "extend" && want.count !== null ? `guest_count=${want.count}` : "",
      kind === "extend" && want.minutes !== null ? `minutes=${want.minutes}` : "",
      kind === "extend" && want.price !== null ? `price=${want.price}` : "",
    ]
      .filter(Boolean)
      .join("&");
    const path = `/api/visits/${visitId}/course-entries/${entryId}/${kind === "extend" ? "extend-preview" : "unlimited-preview"}${q ? `?${q}` : ""}`;
    // スワイプを続けて変えたときは、最後に選んだ値の答えだけを使う
    const my = ++seq.current;
    setLoading(true);
    setFresh(false);
    setError(null);
    api<ExtendOption | UnlimitedPreview>(path)
      .then((d) => {
        if (my !== seq.current) return;
        if (kind === "extend") setExt(d as ExtendOption);
        else setUnl(d as UnlimitedPreview);
        setFresh(true);
      })
      .catch((e) => my === seq.current && setError(errorMessage(e)))
      .finally(() => my === seq.current && setLoading(false));
  }, [visitId, entryId, kind, optionId, withOption, want]);

  /** 人数・時間・料金を変える。送る内容が変わるので、確定のキーも新しくする */
  function change(next: Partial<ExtendWant>) {
    setIdem(newIdempotencyKey());
    setWant((w) => ({ ...w, ...next }));
  }

  // ダイヤルに出す値は、選んだ値（サーバーの答えを待つあいだも戻さない）
  const minutes = want.minutes ?? ext?.base_minutes ?? 0;
  const price = want.price ?? Number(ext?.base_unit_price ?? 0);
  // 画面の見込みが、選んでいる人数・時間・料金の答えになっているか（なっていなければ押せない）
  const matches =
    !!ext && ext.minutes === minutes && Number(ext.unit_price) === price && (want.count === null || ext.guest_count === want.count);
  const termsChanged = !!ext && (minutes !== ext.base_minutes || price !== Number(ext.base_unit_price));

  async function confirm() {
    if (kind === "extend" && (!ext || !matches)) return;
    setBusy(true);
    setError(null);
    try {
      const path = `/api/visits/${visitId}/course-entries/${entryId}/${kind === "extend" ? "extend" : "change-unlimited"}`;
      // 人数・時間・料金は、確認画面に出ている値（サーバーが在席人数の範囲・値の範囲を確かめる）。時間・料金は候補から変えたときだけ送る
      const body =
        kind === "extend" && ext
          ? {
              ...(withOption ? { option_id: optionId } : {}),
              guest_count: ext.guest_count,
              ...(termsChanged ? { minutes: ext.minutes, price: Number(ext.unit_price) } : {}),
            }
          : {};
      const v = await api<Visit & { created_line_id?: number }>(path, { method: "POST", body, idempotencyKey: idem });
      onDone({
        visit: v,
        kind,
        amount: kind === "extend" ? ext!.amount : unl!.amount,
        toEnd: kind === "extend" ? ext!.to_planned_end_at : null,
        minutes: kind === "extend" ? ext!.minutes : null,
      });
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const ready = fresh && (kind === "extend" ? matches : !!unl);
  // 延長は、選んでいる時間で題を出す（「1卓 30分延長」→ 60分にしたら「1卓 1時間延長」）。用語の言い換えも効かせる
  const shownTitle = tx(kind === "extend" && ext ? `${ext.table_name} ${extendLabel(minutes)}` : title);

  return (
    <Modal
      title={shownTitle}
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
      {(kind === "extend" ? !ext : !unl) && !error && <Spinner label="料金を確認中…" />}
      {kind === "extend" && ext && (
        <div className="space-y-2 text-center">
          <div className="text-xl font-bold">{ext.label || `${ext.guest_count}名`}</div>
          <ExtendTermsPicker ext={ext} minutes={minutes} price={price} onChange={(m, p) => change({ minutes: m, price: p })} />
          <div className="text-xl num" aria-busy={loading}>
            終了 {fmtTime(ext.from_planned_end_at)} → <strong className="text-4xl">{fmtTime(ext.to_planned_end_at)}</strong>
          </div>
          <div className="text-5xl font-bold num" style={{ color: "var(--color-warn)", opacity: matches ? 1 : 0.4 }} data-testid="extend-amount">
            ＋{yen(ext.amount)}
          </div>
          {ext.can_choose_count && <ExtendCountStepper count={want.count ?? ext.guest_count} max={ext.max_guest_count} busy={busy} onChange={(n) => change({ count: n })} />}
          <div className="flex flex-wrap items-center justify-center gap-2" style={{ color: "var(--color-muted)" }}>
            <span>
              {ext.can_choose_count ? `${yen(ext.unit_price)} × ${ext.guest_count}名 ・ ` : ""}
              {ext.minutes}分<Tx>延長（元の終了予定時刻から加算）</Tx>
            </span>
            {termsChanged && (
              <button type="button" className="btn btn-sm" disabled={busy} onClick={() => change({ minutes: null, price: null })}>
                もとの時間・料金に戻す
              </button>
            )}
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
