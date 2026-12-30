/** 領収書・経費登録（apps.expenses）の API 型。金額は文字列の Decimal。 */
import type { Money } from "./types";

export type ReceiptStatus = "draft" | "ocr_running" | "pending" | "approved" | "returned" | "rejected" | "voided";
export type ReceiptPaymentMethod = "store_cash" | "owner_personal" | "bank" | "card" | "other";
export type TaxBreakdownRow = { rate: string; taxable_incl: string; tax: string | null };
/** 品目ごとに科目を分けた 1 行（rate は "8" / "10" / "0"、税率の記載が無い分は ""。amount は税込の円） */
export type AccountLine = { account: string; rate: string; amount: string; items: string; account_name?: string };

export type OcrInfo = {
  status: "none" | "running" | "done" | "failed" | "skipped";
  status_label: string;
  provider: string;
  model: string;
  error: string;
  date: string | null;
  vendor: string;
  total: Money | null;
  tax_breakdown: TaxBreakdownRow[];
  invoice_number: string;
  summary: string;
  missing_fields: string[];
  warnings: { code: string; message: string }[];
  is_receipt: boolean;
  receipt_count: number;
  suggested_accounts?: { key: string; reason: string }[];
  suggested_account_key?: string;
  /** AI が選んだ勘定科目の名前（承認できる人にだけ返る） */
  suggested_account_name?: string;
  /** AI が品目ごとに科目を分けた案（税率ごとの内訳・金額に合わせ済み。科目が 1 つなら空。承認できる人にだけ返る） */
  account_lines?: AccountLine[];
  cost_jpy?: Money;
};

/** スタッフ向け（科目・税区分・承認メモは含まれない） */
export type Receipt = {
  id: number;
  status: ReceiptStatus;
  status_label: string;
  payment_method: ReceiptPaymentMethod;
  payment_method_label: string;
  store: number;
  store_name: string;
  file_name: string;
  content_type: string;
  quality_flags: string[];
  receipt_date: string | null;
  vendor: string;
  total_amount: Money | null;
  tax_breakdown: TaxBreakdownRow[];
  invoice_number: string;
  summary: string;
  memo: string;
  ocr: OcrInfo;
  return_reason: string;
  reject_reason: string;
  submitted_at: string | null;
  submitted_by_name: string;
  reviewed_at: string | null;
  version: number;
  can_edit: boolean;
  /** 登録した人が自分で取り消せるか（AI の仕分けでそのまま帳簿に入ったものも取り消せる） */
  can_void: boolean;
  /** 却下・取消から、金額・日付を入れ直してもう一度登録できるか */
  can_restore: boolean;
  /** AI の仕分け（科目・税率）のまま帳簿に入った（人の承認なし） */
  auto_approved: boolean;
  /** 店舗現金でレジから引いた出金（登録した時点で引く。レジ締めの理論現金・手残りから引かれる）。無ければ null */
  register_cash: { amount: Money; business_date: string; day_open: boolean; reserved: boolean } | null;
  has_duplicate_warning: boolean;
  /** そのまま登録できず、下書きに残した理由（読み取れなかった項目など）。下書き以外は空 */
  check_note: string;
  /** 店舗現金で登録済みだが、レジが開いていないのでまだ引いていない（次に開店したときにレジから引いて帳簿に入れる） */
  register_wait: boolean;
  created_at: string;
  poll_after_ms?: number;
};

export type DuplicateCandidate = { receipt_id: number; reasons: string[]; status: string; date: string | null; amount: Money | null; vendor: string; store_id: number; distance?: number; similarity?: number | null };
export type CashMovementCandidate = { cash_movement_id: number; amount: Money; reason: string; occurred_at: string; amount_match: boolean; business_day_status: string };

/** 承認者向け（全項目） */
export type ReceiptFull = Receipt & {
  /** 何月分か（使用月・請求月）。月次損益はこの月に入れる。null なら領収書の日付の月 */
  service_months: { from: string; to: string; label: string } | null;
  taxpayer_id: number | null;
  evidence_id: number;
  sha256: string;
  origin: string;
  approved_date: string | null;
  approved_vendor: string;
  approved_amount: Money | null;
  approved_tax_breakdown: TaxBreakdownRow[];
  account: number | null;
  account_key: string | null;
  account_name: string | null;
  /** 品目ごとに科目を分けて帳簿に入れた行。空なら account の 1 科目 */
  account_lines: AccountLine[];
  approved_tax_category: string;
  approved_store: number | null;
  approved_store_name: string | null;
  approved_payment_method: string;
  approved_note: string;
  duplicate_candidates: DuplicateCandidate[];
  duplicate_override_reason: string;
  cash_movement: number | null;
  expense: number | null;
  payable: number | null;
  reviewed_by_name: string;
  corrected_from: number | null;
  /** AI の仕分けでそのまま帳簿に入れられなかった理由（確認待ちに残ったもの） */
  auto_note: string;
  own_journal: boolean;
  /** 帳簿に入れた仕訳の番号（freee 取込用 CSV の伝票番号）と出力状況。帳簿に入っていなければ null */
  journal: { journal_id: number; exported_at: string | null; changed: boolean } | null;
  cash_movement_candidates?: CashMovementCandidate[];
};

export type ReceiptList<T = Receipt> = { items: T[]; total: number; page: number; page_size: number };
export type PendingCounts = Record<ReceiptStatus, number> & { duplicates: number; ocr_failed: number };
export type ReceiptEvent = { id: number; action: string; actor_name: string; at: string; before: Record<string, unknown>; after: Record<string, unknown>; reason: string };

export type PayablePayment = { id: number; payable: number; date: string; amount: Money; method: string; cash_movement: number | null; bank_transaction_ref: number | null; note: string; is_voided: boolean; void_reason: string; created_at: string };
export type Payable = {
  id: number;
  store: number | null;
  store_name: string | null;
  supplier: number | null;
  supplier_name: string | null;
  counterparty: string;
  invoice_date: string;
  due_date: string | null;
  amount: Money;
  tax_rate: Money;
  tax_breakdown: TaxBreakdownRow[];
  account: number | null;
  account_key: string | null;
  account_name: string | null;
  description: string;
  evidence: number | null;
  source: string;
  status: "open" | "partially_paid" | "paid" | "voided";
  paid_amount: Money;
  balance: Money;
  is_voided: boolean;
  void_reason: string;
  payments: PayablePayment[];
  created_at: string;
};

export type RegisterCheckDay = {
  store_id: number;
  store: string;
  date: string;
  business_day_status: string | null;
  pos_expense_total: Money;
  receipt_total: Money;
  difference: Money;
  status: "match" | "diff" | "no_data";
  matched: { cash_movement_id: number; amount: Money; reason: string; account: string; occurred_at: string; receipt_id: number }[];
  no_receipt: { cash_movement_id: number; amount: Money; reason: string; account: string; occurred_at: string }[];
  receipt_without_movement: { receipt_id: number; amount: Money; vendor: string; cash_movement_id: number | null }[];
};
export type RegisterCheckRange = { store_id: number; from: string; to: string; rows: RegisterCheckDay[]; no_receipt_count: number; diff_days: number };

export type AiSettings = { enabled: boolean; provider: string; server_provider: string; available: boolean; reason: string; budget_jpy: Money; spent_jpy: Money; model: string; auto_confirm: boolean };

/** freee 取込用 CSV の状況（scope=receipts はレシートから作った仕訳だけ） */
export type FreeeCsvStatus = {
  from: string | null;
  to: string | null;
  scope: string;
  total: number;
  new: number;
  changed: number;
  last_exported_at: string | null;
  can_mark: boolean;
  /** CSV に出した後に NOXIA で取り消した仕訳（freee 側でも消す必要がある） */
  voided: { id: number; issue_date: string; description: string }[];
};

/** 却下・取消から登録し直したあとのお知らせ（帳簿に入った／AI が読み直している／確認待ち） */
export function restoredMessage(r: { status: ReceiptStatus }): string {
  if (r.status === "approved") return "登録しました（帳簿に入れました）";
  if (r.status === "ocr_running") return "登録しました。AI が読み直しています（終わると帳簿に入ります）";
  return "登録しました（確認待ち）";
}

/** 却下・取消の領収書を消す前の確認の文 */
export const DELETE_CONFIRM = "写真ごと消します。元に戻せません。一度帳簿に入れてから取り消したものは、一覧からは消えますが、写真と取消の記録は「月次損益・経費・証憑」の証憑に残ります（税務の保存のため）。";

export const STATUS_LABELS: Record<ReceiptStatus, string> = {
  draft: "下書き",
  ocr_running: "AI読取中",
  pending: "確認待ち",
  approved: "承認済み",
  returned: "差戻し",
  rejected: "却下",
  voided: "取消",
};

/** 一覧に出す状態の名前。AI の仕分けでそのまま帳簿に入ったものは「AI 仕分け済み」。 */
export function statusLabel(r: { status: ReceiptStatus; status_label: string; auto_approved?: boolean }): string {
  return r.status === "approved" && r.auto_approved ? "AI 仕分け済み" : r.status_label;
}

/** 税率ごとの内訳を「8% ¥1,080 / 10% ¥2,160」の形にする。内訳が無ければ空。 */
export function taxBreakdownText(rows: TaxBreakdownRow[] | undefined, fmt: (v: string) => string): string {
  return (rows ?? []).map((b) => `${Number(b.rate) === 0 ? "対象外" : `${b.rate}%`} ${fmt(b.taxable_incl)}`).join(" / ");
}

export const STATUS_BADGE: Record<ReceiptStatus, string> = {
  draft: "badge",
  ocr_running: "badge badge-accent",
  pending: "badge badge-warn",
  approved: "badge badge-ok",
  returned: "badge badge-danger",
  rejected: "badge",
  voided: "badge",
};

export const PAYMENT_METHODS: { key: ReceiptPaymentMethod; label: string; hint: string }[] = [
  { key: "store_cash", label: "店舗現金", hint: "レジのお金で払った（レジ現金が減ります）" },
  { key: "owner_personal", label: "オーナー個人資金", hint: "オーナーが自分の財布で払った" },
  { key: "bank", label: "銀行振込", hint: "事業用口座から振り込んだ・引き落とされた" },
  { key: "card", label: "クレジットカード", hint: "事業用カードで払った（後日引落し）" },
  { key: "other", label: "その他", hint: "分からないとき（承認するときに決めます）" },
];

export const TAX_CATEGORY_LABELS: Record<string, string> = {
  purchase_10: "課税仕入10%",
  purchase_8: "課税仕入8%（軽減）",
  non_taxable: "非課税",
  out_of_scope: "対象外",
};

export const DUPLICATE_REASON_LABELS: Record<string, string> = {
  sha256: "同じファイル",
  phash: "よく似た画像",
  date_amount_vendor: "同じ日付・金額・支払先",
};
