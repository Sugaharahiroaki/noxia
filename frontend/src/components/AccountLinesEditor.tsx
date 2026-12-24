"use client";

/**
 * 1 枚のレシートを品目ごとに勘定科目で分ける行の入力（例: 飲み物は仕入高、ストロー・ティッシュは消耗品費）。
 * 行の金額は税込。税率ごとの内訳があれば、税率ごとの行の合計を内訳の額に合わせる（サーバーでも同じ確かめをする）。
 * ここでは足し算で合っているかを見せるだけ。税額の計算はサーバー（仕訳）で行う。
 */
import { yen } from "@/lib/format";
import type { Account } from "@/lib/types_books";
import type { AccountLine, TaxBreakdownRow } from "@/lib/types_expenses";

const RATE_LABELS: Record<string, string> = { "8": "8%（軽減）", "10": "10%", "0": "税の対象外", "": "税率の記載なし" };

function int(v: string | number | null | undefined): number {
  const n = Math.round(Number(String(v ?? "").replace(/,/g, "")));
  return Number.isFinite(n) ? n : 0;
}

function rateKey(v: string): string {
  return v === "" || v == null ? "" : String(Number(v));
}

/** 税率ごとに合わせる額。内訳が無ければ金額全部が「税率の記載なし」。内訳の合計が金額に足りない分も「税率の記載なし」。 */
export function lineTargets(amount: string, breakdown: TaxBreakdownRow[]): [string, number][] {
  const out = new Map<string, number>();
  for (const b of breakdown) {
    const v = int(b.taxable_incl);
    if (v > 0) out.set(rateKey(b.rate), (out.get(rateKey(b.rate)) ?? 0) + v);
  }
  const rest = int(amount) - [...out.values()].reduce((s, v) => s + v, 0);
  if (rest > 0) out.set("", (out.get("") ?? 0) + rest);
  return [...out.entries()];
}

/** 承認できない理由（空なら合っている）。 */
export function accountLinesProblems(lines: AccountLine[], amount: string, breakdown: TaxBreakdownRow[]): string[] {
  if (!lines.length) return [];
  const problems: string[] = [];
  if (lines.some((x) => !x.account)) problems.push("科目を選んでいない行があります");
  if (lines.some((x) => int(x.amount) <= 0)) problems.push("金額が 0 円の行があります（いらない行は × で消してください）");
  if (new Set(lines.filter((x) => x.account).map((x) => x.account)).size < 2) problems.push("科目が 1 つだけです。「1 つの科目にまとめる」を押してください");
  const total = lines.reduce((s, x) => s + int(x.amount), 0);
  if (total !== int(amount)) problems.push(`行の合計 ${yen(total)} が金額 ${yen(int(amount))} と合いません`);
  const targets = lineTargets(amount, breakdown);
  if (targets.length > 1 || (targets[0] && targets[0][0] !== "")) {
    for (const [rate, want] of targets) {
      const got = lines.filter((x) => rateKey(x.rate) === rate).reduce((s, x) => s + int(x.amount), 0);
      if (got !== want) problems.push(`${RATE_LABELS[rate] ?? rate} の行の合計 ${yen(got)} が内訳 ${yen(want)} と合いません`);
    }
    const known = new Set(targets.map(([r]) => r));
    if (lines.some((x) => !known.has(rateKey(x.rate)))) problems.push("内訳に無い税率の行があります");
  }
  return problems;
}

/** 金額のいちばん大きい行の科目（代表の科目）。 */
export function primaryOf(lines: AccountLine[]): string {
  return [...lines].sort((a, b) => int(b.amount) - int(a.amount))[0]?.account ?? "";
}

/** 分けずに 1 つの科目 key で、税率ごとの内訳から最初の行を作る（＋空の 1 行）。 */
export function startLines(account: string, amount: string, breakdown: TaxBreakdownRow[]): AccountLine[] {
  const targets = lineTargets(amount, breakdown);
  const rows = targets.map(([rate, v]) => ({ account, rate, amount: String(v), items: "" }));
  return [...rows, { account: "", rate: targets[0]?.[0] ?? "", amount: "", items: "" }];
}

export function AccountLinesEditor({
  lines, accounts, amount, breakdown, disabled, onChange, onMerge,
}: {
  lines: AccountLine[];
  accounts: Account[];
  amount: string;
  breakdown: TaxBreakdownRow[];
  disabled?: boolean;
  onChange: (lines: AccountLine[]) => void;
  /** 「1 つの科目にまとめる」 */
  onMerge: () => void;
}) {
  const targets = lineTargets(amount, breakdown);
  const showRate = targets.length > 1 || (targets[0] !== undefined && targets[0][0] !== "");
  const problems = accountLinesProblems(lines, amount, breakdown);
  const set = (i: number, patch: Partial<AccountLine>) => onChange(lines.map((x, j) => (j === i ? { ...x, ...patch } : x)));
  return (
    <div className="card-2 space-y-2">
      <div className="flex items-center justify-between gap-2">
        <span className="label">品目ごとの勘定科目（金額は税込）</span>
        {!disabled && (
          <button type="button" className="btn btn-sm btn-ghost" onClick={onMerge}>
            1 つの科目にまとめる
          </button>
        )}
      </div>
      {lines.map((x, i) => (
        <div key={i} className="flex flex-wrap items-center gap-2">
          <select className="input" style={{ flex: "1 1 9rem" }} value={x.account} disabled={disabled} onChange={(e) => set(i, { account: e.target.value })}>
            <option value="">科目を選ぶ</option>
            {accounts.map((a) => (
              <option key={a.key} value={a.key}>
                {a.name}
              </option>
            ))}
          </select>
          {showRate && (
            <select className="input" style={{ width: "8.5rem" }} value={rateKey(x.rate)} disabled={disabled} onChange={(e) => set(i, { rate: e.target.value })}>
              {targets.map(([r]) => (
                <option key={r} value={r}>
                  {RATE_LABELS[r] ?? r}
                </option>
              ))}
            </select>
          )}
          <input className="input num" style={{ width: "7.5rem" }} inputMode="numeric" placeholder="金額" value={x.amount} disabled={disabled}
            onChange={(e) => set(i, { amount: e.target.value.replace(/[^\d]/g, "") })} />
          <input className="input" style={{ flex: "2 1 10rem" }} placeholder="品目（例: お茶・水）" value={x.items} maxLength={60} disabled={disabled} onChange={(e) => set(i, { items: e.target.value })} />
          {!disabled && (
            <button type="button" className="btn btn-sm btn-ghost" aria-label="この行を消す" onClick={() => onChange(lines.filter((_, j) => j !== i))}>
              ×
            </button>
          )}
        </div>
      ))}
      {!disabled && (
        <button type="button" className="btn btn-sm" onClick={() => onChange([...lines, { account: "", rate: targets[0]?.[0] ?? "", amount: "", items: "" }])}>
          ＋ 行を足す
        </button>
      )}
      <div className="text-sm" style={{ color: "var(--color-muted)" }}>
        {targets.map(([r, want]) => {
          const got = lines.filter((x) => rateKey(x.rate) === r).reduce((s, x) => s + int(x.amount), 0);
          return (
            <span key={r} className="mr-3 num">
              {showRate ? `${RATE_LABELS[r] ?? r}: ` : "合計: "}
              {yen(got)} ／ {yen(want)}
              {got !== want ? `（${got < want ? "あと" : "多い"} ${yen(Math.abs(want - got))}）` : " ✓"}
            </span>
          );
        })}
      </div>
      {!showRate && <p className="text-sm" style={{ color: "var(--color-muted)" }}>税率の内訳が無いので、各科目の標準の税区分で帳簿に入れます。8% と 10% が混ざるときは、上の「対象額」を入れてください。</p>}
      {!disabled &&
        problems.map((p) => (
          <p key={p} className="badge badge-warn" style={{ whiteSpace: "normal" }}>
            {p}
          </p>
        ))}
    </div>
  );
}

/** 一覧・詳細に出す短い文（例: 「仕入高 1,080円・消耗品費 648円」）。 */
export function accountLinesText(lines: AccountLine[] | undefined, nameOf?: (key: string) => string | undefined): string {
  if (!lines?.length) return "";
  const sums = new Map<string, number>();
  for (const x of lines) {
    const name = x.account_name || nameOf?.(x.account) || x.account;
    sums.set(name, (sums.get(name) ?? 0) + int(x.amount));
  }
  return [...sums.entries()].map(([n, v]) => `${n} ${yen(v)}`).join("・");
}
