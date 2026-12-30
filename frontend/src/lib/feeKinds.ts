/** 名前を選んでその子に付ける明細（呼び・同伴・本指名・場内指名・席移動・キャッチ）。卓詳細の「その他の操作」と、会計のあとに付ける画面で使う。 */
import type { StoreSettings } from "./types";

export type FeeKind = "yobi" | "douhan" | "nomination" | "jounai" | "seat_move" | "catch";

// 並びは設定画面「指名・同伴」と同じ（呼び・同伴・本指名・場内指名・席移動・キャッチ）
export const FEE_LABELS: Record<FeeKind, string> = { yobi: "呼び", douhan: "同伴", nomination: "本指名", jounai: "場内指名", seat_move: "席移動", catch: "キャッチ" };

export const FEE_FIELD = { yobi: "yobi_fee", douhan: "douhan_fee", nomination: "nomination_fee", jounai: "jounai_fee", seat_move: "seat_move_fee", catch: "catch_fee" } as const;

const FEE_ENABLED = {
  yobi: "yobi_enabled",
  douhan: "douhan_enabled",
  nomination: "nomination_enabled",
  jounai: "jounai_enabled",
  seat_move: "seat_move_enabled",
  catch: "catch_enabled",
} as const;

/** 初めは「使わない」の種類（設定で「使う」にしたときだけ出す）。ほかの種類は設定が読めるまでも出す */
const OFF_BY_DEFAULT = new Set<FeeKind>(["seat_move", "catch"]);

/** この店舗で使う種類（店舗設定「呼び・同伴・指名」で使わないことにした種類は出さない） */
export function enabledFeeKinds(st: StoreSettings | null | undefined): FeeKind[] {
  return (Object.keys(FEE_LABELS) as FeeKind[]).filter((k) => (OFF_BY_DEFAULT.has(k) ? st?.[FEE_ENABLED[k]] === true : st?.[FEE_ENABLED[k]] !== false));
}
