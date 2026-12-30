/** API のレスポンス型（金額は Django 側で確定した文字列の Decimal） */

export type Money = string;

export type StoreInfo = {
  id: number;
  name: string;
  code: string;
  is_active: boolean;
  is_demo: boolean;
  company: { id: number; name: string };
  role: string;
  caps: string[];
  read_only: boolean;
  /** 店舗タブレット用のアカウントか。true ならメニューは tablet_menu の画面だけ（管理・経理・設定は PC から） */
  is_tablet: boolean;
  /** タブレットに出す画面（URL のキー。店舗設定の「タブレット」で決める） */
  tablet_menu: string[];
  /** タブレットで、表にない画面も暗証番号（会計の取消と同じ）で開けるか（会社ごと。サーバーの apps/core/tablet.py） */
  tablet_unlock?: boolean;
  /** 鍵を開けたときの操作（オーナーと同じ）。鍵付きの項目をメニューに出すかの判定に使う */
  unlock_caps?: string[];
  /** 店舗の事業者（会計設定で対応付けたもの）。申告方法で経理メニューを出し分ける */
  taxpayer?: { id: number; name: string; entity_type: "corporation" | "sole_proprietor"; filing_method: "" | "freee" | "nta_corner" } | null;
};

export type Me = {
  user: { id: number; username: string; display_name: string; is_platform_operator: boolean; is_active: boolean };
  stores: StoreInfo[];
  companies: { id: number; name: string; role: string; is_active: boolean }[];
  employee: { id: number; display_name: string; company_id: number } | null;
  server_now: string;
};

export type Course = {
  id: number;
  name: string;
  price: Money;
  duration_minutes: number | null;
  extension_price: Money;
  extension_minutes: number;
  /** チャージ料（1人あたり）。0 = チャージなし。入店時に 0円／この額 を選ぶ */
  charge_amount: Money;
  tax_rate: Money;
  is_active: boolean;
  sort_order: number;
  note: string;
  is_unlimited: boolean;
  /** 入店時の入口の区分（セット構成）。空 = 区分なし */
  kind: string;
  extension_options: { id?: number; minutes: number; price: Money; sort_order?: number }[];
  /** このセットが入った伝票はサービス料（TAX）をかけない（消費税はかける）。例: バー料金のセット */
  no_service_charge: boolean;
  /** 伝票で一度でも使ったか。使ったセットは削除できない（非表示にする） */
  in_use?: boolean;
};

export type Category = { id: number; name: string; kind: string; sort_order: number; is_active: boolean };

export type Product = {
  id: number;
  category: number;
  category_name: string;
  category_kind: string;
  name: string;
  /** 注文画面に出す短い名前（空なら商品名） */
  short_name: string;
  price: Money;
  tax_rate: Money;
  is_active: boolean;
  sort_order: number;
  stock_mode: "none" | "bottle" | "shot";
  volume_ml: Money | null;
  shot_ml: Money | null;
  reorder_point: Money | null;
  min_stock: Money | null;
  cost_price: Money | null;
  is_bottle_keepable: boolean;
  note: string;
};

export type Table = { id: number; name: string; capacity: number; sort_order: number; is_active: boolean; color: string; kind: string };

export type StoreSettings = {
  settings_note: string;
  price_basis: "per_person" | "per_group";
  prices_include_tax: boolean;
  default_tax_rate: Money;
  service_charge_enabled: boolean;
  service_charge_rate: Money;
  /** 支払方法ごとの料率（null = 標準の service_charge_rate と同じ）。現金＋カードはカードの料率 */
  service_charge_rate_cash: Money | null;
  service_charge_rate_card: Money | null;
  service_charge_rate_receivable: Money | null;
  /** カード払いの手数料（%）。TAX・サービス料込みの請求額のうちカードで払う分に上乗せ（会計ごとに外せる）。0 = なし */
  card_fee_rate: Money;
  service_charge_target: string;
  service_charge_order: string;
  service_charge_after_discount: boolean;
  tax_rounding: string;
  tax_rounding_unit: number;
  service_charge_rounding: string;
  service_charge_rounding_unit: number;
  total_rounding_unit: number;
  total_rounding_mode: string;
  /** 入店画面でセットの料金・時間を横にスワイプして選ぶ刻み（円・分） */
  entry_price_step: number;
  entry_minutes_step: number;
  unlimited_change_mode: string;
  unlimited_change_price: Money | null;
  unlimited_change_after_ext_mode: string;
  unlimited_change_after_ext_price: Money | null;
  default_unlimited_course: number | null;
  default_unlimited_course_name: string | null;
  nomination_fee: Money | null;
  douhan_fee: Money | null;
  jounai_fee: Money | null;
  /** 呼び（本指名・場内指名とは別の種類）のお客様への料金。null = 未設定 */
  yobi_fee: Money | null;
  /** 使う指名の種類（使わないものは入店・卓の画面に出さない） */
  nomination_enabled: boolean;
  jounai_enabled: boolean;
  yobi_enabled: boolean;
  douhan_enabled: boolean;
  /** 席移動・キャッチ（卓詳細で名前を選んでその子に付ける）の料金と使う。料金 0 = お客様の料金なし、null = 未設定 */
  seat_move_fee: Money | null;
  catch_fee: Money | null;
  seat_move_enabled: boolean;
  catch_enabled: boolean;
  alarm_mode: "10" | "5" | "both";
  /** 途中合流した人の時間。table = 卓の時間（最初に入った人の開始・終了）に合わせる、own = 合流した時刻から別に数える */
  join_time_mode: "table" | "own";
  /** セットの開始時刻をそろえる単位（分）。1 = そろえない（入店した時刻のまま） */
  set_time_unit: number;
  set_time_rounding: "floor" | "ceil";
  /** 時給計算で出勤・退勤の時刻をそろえる単位（分）。1 = そろえない（分給） */
  wage_time_unit: number;
  wage_clock_in_rounding: "floor" | "ceil";
  wage_clock_out_rounding: "floor" | "ceil";
  business_day_switch_time: string;
  default_opening_float: Money;
  receivable_allowed: boolean;
  default_back_confirm_timing: string;
  /** 日払いで源泉所得税を差し引く（既定はオフ。変更は経営者のみ） */
  withholding_enabled: boolean;
  /** お渡しのときにチェックして差し引く控除（報酬総額の%） */
  payout_deductions: PayoutDeductionItem[];
  /** 日払いの額をその日に決める（渡さない日があってもよい。月の残りは月末に締めて翌月に渡す）。既定はオフ = その日の全額を渡す */
  daily_pay_custom: boolean;
  /** お渡し額の端数を切り捨てる単位（円）。1 = 切り捨てない、10 = 10円未満を切り捨てる */
  payout_rounding_unit: number;
  /** 会計取消の 4 桁の暗証番号が設定済みか（番号そのものは返らない） */
  void_pin_set?: boolean;
  /** タブレットからの会計の取消を履歴に残す会社か（見るだけ。NOXIA 側が会社ごとに決める） */
  tablet_void_logged?: boolean;
};

export type PayoutDeductionItem = { code: string; label: string; percent: Money; default_on: boolean };

export type Alarm = {
  level: "warn10" | "warn5" | "overdue";
  label: string;
  remaining_seconds: number;
  planned_end_at: string;
};

export type FloorAlarm = Alarm & {
  visit_id: number;
  slip_number: number;
  visit_public_id: string;
  table_name: string;
  entry_id: number;
  label: string;
  course_name: string;
};

export type CourseEvent = {
  id: number;
  kind: string;
  performed_by_name: string;
  performed_at: string;
  from_planned_end_at: string | null;
  to_planned_end_at: string | null;
  amount: Money | null;
  note: string;
};

export type CourseEntry = {
  id: number;
  visit: number;
  label: string;
  guest_count: number;
  course: number;
  course_name: string;
  course_price: Money;
  extension_price: Money;
  extension_minutes: number;
  started_at: string;
  planned_end_at: string | null;
  is_unlimited: boolean;
  extension_count: number;
  ended_at: string | null;
  employee: number | null;
  employee_name: string | null;
  is_active: boolean;
  alarm: Alarm | null;
  events?: CourseEvent[];
  /** 在席人数（客の行が無い伝票ではセットの人数と同じ） */
  present_count: number;
  /** 時間を数えないセット（全員が退店した・ほかのセットだけ延長して置いていかれた = 帰った人）。残り時間・超過を出さない */
  timer_off?: boolean;
  /** 入店時のセット構成の「サービス料をかけない」 */
  no_service_charge?: boolean;
};

export type Tag ={ id: number; name: string; color: string; show_on_floor: boolean; sort_order: number; is_active: boolean };
export type VisitTagInfo = { id: number; name: string; color: string; show_on_floor: boolean };

/** 延長の候補 1 件の見込み（GET extend-options）。option_id が null なら従来の延長 */
export type ExtendOption = {
  option_id: number | null;
  amount: Money;
  unit_price: Money;
  minutes: number;
  from_planned_end_at: string;
  to_planned_end_at: string;
  /** 延長する人数（指定が無ければ前の延長と同じ人数・初めては在席の全員） */
  guest_count: number;
  /** 選べる上限（在席人数） */
  max_guest_count: number;
  /** 人数を選べるか（1 人あたりの料金で、在席が 2 名以上） */
  can_choose_count: boolean;
  table_name: string;
  label: string;
  /** 候補のままの時間・単価（確認画面で時間・料金を変えたときの「戻す」の先） */
  base_minutes: number;
  base_unit_price: Money;
  /** 1 人あたりの料金か（false = 1 組あたり） */
  per_person: boolean;
  /** 確認画面で横にスワイプして時間・料金を選ぶ刻み（入店時と同じ店舗設定） */
  price_step: number;
  minutes_step: number;
};

export type BackTarget = { employee: number; employee_name: string; share_type: "percent" | "fixed"; share_value: Money };

export type OrderLine = {
  id: number;
  visit: number;
  line_type: "course_set" | "extension" | "course_change" | "nomination" | "jounai" | "yobi" | "douhan" | "seat_move" | "catch" | "product" | "discount" | "charge";
  line_type_label: string;
  course_entry: number | null;
  product: number | null;
  name: string;
  unit_price: Money;
  quantity: Money;
  amount: Money;
  tax_rate: Money;
  tax_included: boolean;
  /** 延長明細が延ばした分数（古い明細は null） */
  extension_minutes: number | null;
  category_kind: string;
  status: "active" | "cancelled";
  cancel_reason: string;
  cancelled_by_name: string;
  cancelled_at: string | null;
  discount_reason: string;
  /** 商品の値引き: 1 つあたりの値引き額（unit_price・amount は値引き後。0 = 値引きなし。理由は discount_reason） */
  unit_discount: Money;
  /** 会計のあとに付けた呼び・同伴など: お客様に請求していない料金（amount は 0）。null = ふつうの明細 */
  uncharged_fee?: Money | null;
  checkout: number | null;
  note: string;
  back_targets: BackTarget[];
  created_at: string;
};

export type Quote = {
  subtotal: Money;
  discount_total: Money;
  service_charge: Money;
  service_charge_tax: Money;
  tax_total: Money;
  tax_breakdown: { rate: string; taxable_excl: string; tax: string; total_incl: string }[];
  total_before_rounding: Money;
  rounding_adjustment: Money;
  total: Money;
  total_excl_tax: Money;
  breakdown: Record<string, Money>;
  line_ids?: number[];
  /** 料率を決めた支払方法（"" = 標準の料率） */
  method?: "" | RateMethod;
  service_charge_rate?: Money;
  /** カード払いの手数料（method が card で、店の料率が 0 より大きいときだけ。total に含む） */
  card_fee_rate?: Money;
  card_fee_waived?: boolean;
  /** 手数料をかけた金額（カードで払う分の、手数料の前） */
  card_fee_base?: Money;
  card_fee?: Money;
  /** カードで決済する金額（card_fee_base + card_fee） */
  card_amount?: Money;
  /** 手数料の前の請求額 */
  amount_before_card_fee?: Money;
  /** 支払方法で金額が変わる店だけ。支払方法ごとの料率・サービス料（税込）・合計（カードは全額カードのとき） */
  by_method?: Partial<
    Record<
      RateMethod,
      { rate: Money; service_charge: Money; tax_total: Money; rounding_adjustment: Money; total: Money; card_fee_rate?: Money; card_fee?: Money; amount_before_card_fee?: Money }
    >
  >;
};

/** サービス料率を決める支払方法（現金＋カードは card） */
export type RateMethod = "cash" | "card" | "receivable";

export type Payment = {
  id: number;
  method: "cash" | "card" | "receivable";
  method_label: string;
  amount: Money;
  tendered: Money | null;
  change_amount: Money;
  paid_at: string;
  status: string;
  card_reference: string;
  note: string;
  business_date: string;
};

export type CheckoutBrief = {
  id: number;
  /** 会計 ID（連番にしないランダムな英数字） */
  public_id: string;
  number: number;
  kind: "full" | "partial";
  status: "confirmed" | "voided";
  business_date: string;
  confirmed_at: string;
  total: Money;
  payments: Payment[];
  /** 領収額（現金＋カード。未収は含めない）。0 なら全額ツケで、領収書は出さない */
  receipt_amount: Money;
};

export type Refund = {
  id: number;
  checkout: number;
  payment: number | null;
  business_date: string;
  method: string;
  method_label: string;
  amount: Money;
  reason: string;
  refunded_at: string;
  recorded_by_name: string;
  terminal_refund_done: boolean;
  note: string;
};

export type Checkout = CheckoutBrief & {
  visit: number;
  /** 伝票 ID（連番にしないランダムな英数字） */
  visit_public_id: string;
  visit_slip_number: number;
  visit_table_name: string;
  status_label: string;
  confirmed_by_name: string;
  subtotal: Money;
  discount_total: Money;
  service_charge: Money;
  tax_total: Money;
  tax_breakdown: { rate: string; taxable_excl: string; tax: string; total_incl: string }[];
  total_before_rounding: Money;
  rounding_adjustment: Money;
  total_excl_tax: Money;
  /** カード払いの手数料（total に含む） */
  card_fee: Money;
  breakdown: Record<string, Money>;
  settings_snapshot: Record<string, unknown>;
  void_reason: string;
  voided_at: string | null;
  voided_by_name: string;
  note: string;
  refunds: Refund[];
  lines: OrderLine[];
};

export type Visit = {
  id: number;
  /** 伝票 ID（連番にしないランダムな英数字） */
  public_id: string;
  business_date: string;
  slip_number: number;
  table: number;
  table_name: string;
  status: "open" | "closed" | "cancelled";
  status_label: string;
  opened_at: string;
  closed_at: string | null;
  guest_count: number;
  customer: number | null;
  customer_name: string;
  customer_display: string;
  primary_employee: number | null;
  primary_employee_name: string | null;
  note: string;
  cancel_reason: string;
  course_entries: CourseEntry[];
  lines: OrderLine[];
  /** 客の行（入店ウィザードで客ごとに指定したとき。無い伝票は空） */
  guests: VisitGuest[];
  tags: VisitTagInfo[];
  /** 在席人数。guest_count は来店した人数（退店しても減らない） */
  present_count: number;
  checkouts: CheckoutBrief[];
  created_at: string;
  /** サービス料をかけない伝票（「サービス料をかけない」のセットが入っている）。金額は quote がそのまま正 */
  no_service_charge?: boolean;
  quote?: Quote;
  server_now?: string;
};

export type Designation = "" | "nomination" | "jounai" | "yobi" | "douhan";

export type VisitGuest = {
  id: number;
  seq: number;
  label: string;
  course_entry: number | null;
  employee: number | null;
  employee_name: string | null;
  designation: Designation;
  fee_line: number | null;
  status: "present" | "left";
  status_label: string;
  joined_at: string;
  left_at: string | null;
};

/** 入店前の見積（POST /api/visits/preview。保存しない） */
export type VisitPreview = {
  lines: { line_type: string; name: string; unit_price: Money; quantity: number; amount: Money; duration_minutes?: number | null }[];
  quote: Quote;
  /** 「サービス料をかけない」のセットを選んでいる */
  no_service_charge?: boolean;
  guest_count: number;
};

export type VisitBrief = {
  id: number;
  /** 伝票 ID（連番にしないランダムな英数字。画面・印刷にはこれを出す） */
  public_id: string;
  business_date: string;
  /** 店舗内の通し番号（内部用。画面には出さない） */
  slip_number: number;
  table: number;
  table_name: string;
  status: "open" | "closed" | "cancelled";
  opened_at: string;
  guest_count: number;
  customer_display: string;
  primary_employee_name: string | null;
  note: string;
  course_entries: CourseEntry[];
  line_count: number;
  running_total: Money | null;
  /** ホールに出すタグだけ */
  tags: VisitTagInfo[];
  present_count: number;
};

export type FloorState = {
  server_now: string;
  business_date: string;
  business_day: { id: number; date: string; status: string; opening_float: Money } | null;
  alarm_mode: "10" | "5" | "both";
  tables: FloorTable[];
  alarms: FloorAlarm[];
  open_visit_count: number;
  /** 当営業日の集計（サーバー計算）。未精算＝営業中伝票の合計、精算済＝確定済み会計の合計 */
  unpaid_total: Money;
  paid_total: Money;
  sales_total: Money;
  /** 営業中の伝票に付いている従業員（担当・指名・同伴）。待機キャストの判定に使う */
  engaged_employee_ids: number[];
};

export type FloorTable = { id: number; name: string; capacity: number; color: string; kind: string; visits: VisitBrief[] };

export type Handwrite = {
  checkout_id: number;
  checkout_number: number;
  checkout_public_id: string;
  status: string;
  slip_number: number;
  visit_public_id: string;
  table_name: string;
  business_date: string;
  confirmed_at: string;
  kind: "full" | "partial";
  scope_note: string;
  total: Money;
  total_excl_tax: Money;
  tax_total: Money;
  tax_breakdown: { rate: string; taxable_excl: string; tax: string; total_incl: string }[];
  service_charge: Money;
  discount_total: Money;
  rounding_adjustment: Money;
  cash_paid: Money;
  card_paid: Money;
  receivable_amount: Money;
  cash_tendered: Money;
  cash_change: Money;
  visit_total_all_checkouts: Money;
  other_checkouts: { id: number; number: number; public_id: string; total: Money }[];
  lines: { name: string; amount: Money; line_type: string }[];
};

export type Employee = {
  id: number;
  full_name: string;
  display_name: string;
  hired_on: string | null;
  left_on: string | null;
  is_active: boolean;
  note: string;
  user: number | null;
  user_username: string | null;
  login_enabled: boolean;
  assignments: { id: number; store: number; store_name: string; role: string; is_active: boolean; started_on: string | null; ended_on: string | null }[];
  this_store_role: string | null;
  /** この店舗での今の出勤状態（一覧取得時のみ） */
  shift_status?: "working" | "on_break" | "left" | "off" | null;
  shift_since?: string | null;
  created_at: string;
};

export type CashMovement = {
  id: number;
  business_day: number;
  kind: string;
  kind_label: string;
  amount: Money;
  reason: string;
  employee: number | null;
  employee_name: string | null;
  occurred_at: string;
  performed_by_name: string;
  is_voided: boolean;
  void_reason: string;
  item?: number | null;
  item_name?: string;
};

/** 入出金項目（店舗ごとのマスタ。その他入金・その他出金を分けて記録する） */
export type CashItem = { id: number; name: string; direction: "in" | "out"; direction_label: string; affects_profit: boolean; affects_cash: boolean; sort_order: number; is_active: boolean };

/** 名称変更（POS・集計画面の業務用語） */
export type TermRow = { key: string; default: string; description: string; label: string; overridden: boolean };

export type DaySummary = {
  opening_float: Money;
  cash_sales: Money;
  card_sales: Money;
  receivable_sales: Money;
  sales_total: Money;
  checkout_count: number;
  guest_count: number;
  receivable_collected_cash: Money;
  receivable_collected_card: Money;
  cash_refunds: Money;
  card_refunds: Money;
  cash_in_other: Money;
  cash_out_expense: Money;
  cash_out_daily_pay: Money;
  cash_out_other: Money;
  cash_out_mid_collection: Money;
  theoretical_cash: Money;
  bank_deposits_total: Money;
  net_estimate: Money;
};

export type DailyPayout = {
  employee_id: number;
  employee_name: string;
  work_date: string;
  /** monthly: 月払いの人（日払いでは渡さず、月末締めで渡す）。custom: その日に額を決める日払いの人（お渡し待ちにしない） */
  status: "working" | "ready" | "partial" | "paid" | "nothing" | "missing_wage" | "absent" | "monthly" | "custom";
  working: boolean;
  on_break: boolean;
  open_shift_id: number | null;
  shifts: { shift_id: number; clock_in: string; clock_out: string | null; minutes: number; pay_minutes?: number; hourly_wage: Money | null; amount: Money; send_count: number; send_amount: Money }[];
  worked_minutes: number;
  /** 時給の計算に使った勤務時間（出勤・退勤の時刻を店舗設定の単位にそろえた分）。worked_minutes と同じなら分給 */
  pay_minutes?: number;
  wage_amount: Money;
  /** ドライバーの送り（件数・金額） */
  send_count: number;
  send_amount: Money;
  /** 送り 1 件の額（その日に有効な設定）。null = 送りの報酬がない人（退勤のときに件数を聞かない） */
  send_rate: Money | null;
  /** 確定バック（お渡しのプラスは除く） */
  back_confirmed: Money;
  back_pending: Money;
  /** その日にお渡しにプラスした額（見込み ?addition= のときは打った額を含む） */
  addition_amount?: Money;
  /** 「渡した」の確認画面で、お渡しに任意の額をプラスできるか（会社ごと・日払いの人だけ） */
  payout_addition?: boolean;
  gross_amount: Money;
  paid_amount: Money;
  withheld_amount: Money;
  deducted_amount: Money;
  settled_amount: Money;
  /** 未精算の報酬（源泉所得税・その他控除を引く前） */
  remaining_gross: Money;
  /** いま全部渡すときの額（源泉所得税・その他控除を引いた後） */
  remaining_amount: Money;
  /**
   * daily_settlement: 日払い＋締め払い（1日の日払いは固定額まで、残りは締め）。daily: その日の全額を渡す。monthly: 月払い（日払いでは渡さない）。
   * daily_custom: その日に額を決める日払い（店舗設定。月の残りの範囲で渡し、月末の残りは翌月に締め払い）
   */
  pay_plan: "daily" | "daily_settlement" | "daily_custom" | "monthly";
  /** その日に額を決める日払いの人だけ: 今月の累計・渡した額・残り（いま渡せる上限） */
  month?: CustomPayMonth;
  payment_method_label: string;
  /** 日払い＋締め払いの人の 1日の日払いの額 */
  daily_fixed_amount: Money | null;
  /** その日の日払いの額のうち、まだ渡していない額 */
  daily_fixed_remaining: Money | null;
  /** 今日渡す額（「渡した」で渡す額）。日払い＋締め払いの人は固定額まで */
  daily_due_amount: Money;
  /** 締めに回す額（日払い＋締め払いの人だけ。支払集計の残額に入る） */
  carry_amount: Money;
  missing_wage_setting: boolean;
  items: PayItem[];
  tax: PayoutTax | null;
  payments: {
    id: number;
    amount: Money;
    withholding_amount: Money;
    deduction_amount: Money;
    deduction_items: PayoutDeductionRow[];
    paid_at: string;
    cash_movement_id: number | null;
    method: string;
  }[];
};

/** 差し引く控除（optional: 店舗の控除項目でチェックしたもの） */
export type PayoutDeductionRow = { code: string; label: string; calc: string; value: Money; amount: Money; optional?: boolean };

/** 店舗の控除項目の選択肢（amount: チェックしたら今回引く額、done: 同じ日の支払いで引き済み） */
export type PayoutDeductionOption = { code: string; label: string; percent: Money; default_on: boolean; amount: Money; done: boolean; checked: boolean };

export type PayItem = { code: string; label: string; amount: Money; withholding_target: boolean };

/** お渡し時の源泉所得税の見込み（サーバー計算） */
export type PayoutTax = {
  withholding_enabled: boolean;
  category: "hostess_fee" | "salary" | "undetermined";
  category_label: string;
  confirmed: boolean;
  /** disabled: 店舗設定で源泉所得税を差し引かない */
  status: "calculated" | "needs_review" | "external" | "settled" | "disabled" | "none";
  reasons: string[];
  period_start: string | null;
  period_end: string | null;
  target_amount: Money;
  deduction_available: Money;
  deduction_applied: Money;
  withholding_amount: Money;
  rate_percent: Money;
  rule_version: string;
  explanation: string;
  other_deductions: PayoutDeductionRow[];
  other_deduction_amount: Money;
  deduction_options: PayoutDeductionOption[];
  /** お渡し額（店舗設定の単位で端数を切り捨てたあと） */
  net_amount: Money;
  /** 店舗の控除項目をどれもチェックしないときのお渡し額（端数を切り捨てる前） */
  net_without_options: Money;
  /** お渡し額の端数を切り捨てる単位（店舗設定。1 = 切り捨てない） */
  rounding_unit: number;
  /** net_amount で切り捨てた端数 */
  rounding_amount: Money;
};

/** その日に額を決める日払い: その月（1 日〜その営業日）の累計・渡した額・残り（サーバー計算） */
export type CustomPayMonth = {
  period_start: string;
  period_end: string;
  worked_days: number;
  /** 今月の報酬の累計 */
  gross_amount: Money;
  /** 今月渡した額 */
  paid_amount: Money;
  withheld_amount: Money;
  deducted_amount: Money;
  /** 残り（控除・源泉所得税を引く前） */
  balance_amount: Money;
  missing_wage_setting: boolean;
  /** いま全部渡すときに引く控除 */
  deductions: PayoutDeductionRow[];
  deduction_options: PayoutDeductionOption[];
  other_deduction_amount: Money;
  withholding_amount: Money;
  withholding_status: string;
  category: string;
  /** いま渡せる上限（残りから控除・源泉所得税を引いた額） */
  available_amount: Money;
  /** 先月の残り（「支払集計・締め払い」で渡す分）。一覧のときだけ付く */
  previous: { period_start: string; period_end: string; gross_amount: Money; balance_amount: Money } | null;
};

export type DailyPayoutList = {
  work_date: string;
  rows: DailyPayout[];
  /** 店舗設定「日払いの額をその日に決める」 */
  daily_pay_custom: boolean;
  /** その日に額を決める日払いの人の合計（available: 今月の残り、previous_*: 先月の残りがある人数と合計） */
  custom_totals: { count: number; available: Money; previous_count: number; previous_balance: Money };
  totals: { gross: Money; paid: Money; withheld: Money; deducted: Money; remaining: Money; carry: Money; unpaid_count: number; working_count: number; tax_review_count: number };
  withholding_enabled: boolean;
  /** お渡しに任意の額をプラスできる会社か */
  payout_addition?: boolean;
  notice: string;
};

/**
 * 本日のお渡しの「名前だけの一覧」（/api/staff/daily-payouts?view=names）。
 * 金額・時給・バック・勤務時間は入っていない。名前を押した人の分だけ ?employee=ID で読む
 */
export type DailyPayoutNames = {
  work_date: string;
  rows: { employee_id: number; employee_name: string; status: DailyPayout["status"]; working: boolean; on_break: boolean; paid_today: boolean }[];
  daily_pay_custom: boolean;
  /** 人数だけ（previous_count: 先月の残りがある人数） */
  counts: { unpaid_count: number; working_count: number; tax_review_count: number; previous_count: number };
  has_payments: boolean;
};

export type BusinessDay = {
  id: number;
  date: string;
  status: "open" | "closed";
  opened_at: string;
  opened_by_name: string;
  opening_float: Money;
  opening_float_carried: boolean;
  closed_at: string | null;
  closed_by_name: string;
  cash_sales: Money;
  card_sales: Money;
  receivable_sales: Money;
  theoretical_cash: Money;
  counted_cash: Money | null;
  denominations: Record<string, number>;
  difference: Money | null;
  difference_reason: string;
  /** 現金が足りなかったときの扱い（unknown = 原因不明、loss = お釣りの渡し間違い・なくした）。多い・差なしは空 */
  difference_kind: "" | "unknown" | "loss";
  /** 扱いごとの帳簿の科目名（個人事業主: 原因不明 → 事業主貸）。事業者が未設定なら空 */
  shortage_accounts?: { unknown?: string; loss?: string };
  next_day_float: Money | null;
  set_aside_amount: Money | null;
  shortage_amount: Money | null;
  note: string;
  revisions: { id: number; changed_by_name: string; changed_at: string; reason: string; before: Record<string, unknown>; after: Record<string, unknown> }[];
  summary: DaySummary;
  precheck: { code: string; message: string; blocking?: boolean }[];
  open_visits?: { visit_id: number; slip_number: number; public_id: string; table_name: string }[];
  movements: CashMovement[];
  bank_deposits: { id: number; amount: Money; deposited_at: string; note: string }[];
};

export type CashCurrent = {
  business_date_today: string;
  day: BusinessDay | null;
  last_closed_day: BusinessDay | null;
  suggested_opening_float: Money;
  suggested_from_previous_day: boolean;
  previous_day: { date: string; next_day_float: Money } | null;
  server_now: string;
};

export type Receivable = {
  id: number;
  checkout: number;
  checkout_number: number;
  checkout_public_id: string;
  customer: number | null;
  customer_name: string | null;
  debtor_name: string;
  amount: Money;
  collected_amount: Money;
  remaining: Money;
  status: string;
  business_date: string;
  note: string;
  collections: { id: number; business_date: string; method: string; amount: Money; collected_at: string; note: string }[];
  created_at: string;
};

export type Customer = {
  id: number;
  store: number;
  store_name: string;
  is_own_store: boolean;
  display_name: string;
  phone: string;
  contact_note: string;
  assigned_employee: number | null;
  assigned_employee_name: string | null;
  memo: string;
  shared_in_company: boolean;
  is_active: boolean;
  active_bottles: number;
  created_at: string;
};

// --- カード決済端末 ---
export type TerminalMode = "off" | "mock" | "mock_disabled" | "sandbox" | "production" | "production_blocked" | "incomplete" | "square_pos";

export type TerminalStatusInfo = {
  mode: TerminalMode;
  enabled: boolean;
  is_mock: boolean;
  terminals: { id: number; name: string }[];
  needs_attention: TerminalPayment[];
};

export type TerminalPaymentStatus = "pending" | "approved" | "completed" | "declined" | "canceled" | "needs_attention";

export type TerminalPayment = {
  id: number;
  visit: number;
  slip_number: number;
  visit_public_id: string;
  table_name: string;
  terminal: number;
  terminal_name: string;
  provider: string;
  is_mock: boolean;
  amount: string;
  cash_amount: string;
  cash_tendered: string | null;
  /** カード払いの手数料（amount に含む）と、この会計では外したか */
  card_fee: string;
  card_fee_waived: boolean;
  change_amount: string;
  line_ids: number[];
  status: TerminalPaymentStatus;
  status_label: string;
  error_message: string;
  provider_payment_id: string;
  provider_verified: boolean;
  /** Square リーダー: 処理中のあいだだけ、Square のアプリを開く URL（square-commerce-v1://…） */
  handoff_url: string | null;
  checkout: number | null;
  checkout_number: number | null;
  checkout_public_id: string | null;
  requested_by_name: string;
  created_at: string;
  finished_at: string | null;
  resolved_at: string | null;
  resolution_note: string;
};

export type TerminalConfig = {
  provider: "none" | "mock" | "square" | "square_pos";
  square_environment: "sandbox" | "production";
  square_location_id: string;
  square_access_token?: string;
  square_webhook_signature_key?: string;
  square_access_token_masked: string;
  square_webhook_signature_key_masked: string;
  square_webhook_url: string;
  square_application_id: string;
  square_pos_callback_url: string;
  note: string;
  webhook_path: string | null;
  mode: TerminalMode;
  live_enabled: boolean;
  mock_allowed: boolean;
  updated_at: string;
};

export type CardTerminalDevice = {
  id: number;
  name: string;
  provider: string;
  provider_label: string;
  device_id: string;
  status: "unpaired" | "pairing" | "paired" | "disabled";
  status_label: string;
  pairing_code: string;
  pairing_expires_at: string | null;
  paired_at: string | null;
  is_active: boolean;
};

// --- レシートプリンター ---
export type PrinterConfig = {
  enabled: boolean;
  printer_name: string;
  model_name: string;
  connection: "tm_print_assistant";
  paper_width: 80 | 58;
  print_bill: boolean;
  print_statement: boolean;
  print_estimate: boolean;
  print_receipt: boolean;
  print_ryoshusho: boolean;
  print_closing: boolean;
  shop_name: string;
  shop_name_default: string;
  address1: string;
  address2: string;
  address3: string;
  phone: string;
  invoice_number: string;
  receipt_message: string;
  ryoshusho_proviso: string;
  stamp_box_from: string | null;
  updated_at: string;
};

/** bill = 会計伝票・statement = 精算伝票・estimate = 概算伝票（この 3 つは会計の前）、receipt = 会計のあとの精算伝票（入金内訳つき。これまでのレシート）、closing = レジ締め伝票（営業日の集計） */
export type SlipKind = "bill" | "statement" | "estimate" | "receipt" | "ryoshusho" | "closing" | "test";

/** 桁をそろえた列の 1 セル。width は等倍の半角の桁数、w / h は横・縦の倍率、underline は文字の下の線 */
export type SlipCell = { text: string; width: number; align: "left" | "center" | "right"; w: 1 | 2; h: 1 | 2; bold: boolean; underline: "" | "dashed" | "double" };

export type SlipRow = {
  kind: "text" | "pair" | "cols" | "section" | "rule" | "feed";
  left: string;
  right: string;
  align: "left" | "center" | "right";
  size: 1 | 2;
  bold: boolean;
  /** rule の線: "" = 破線 / solid = 実線 / double = 二重線 */
  style: "" | "solid" | "double";
  cells: SlipCell[];
};

/** 絵として印字する伝票（横型の領収書）の描く命令。座標は 80mm の紙の印字ドット（左上が原点。text の y は文字の下端） */
export type SlipCanvasOp =
  | { op: "text"; x: number; y: number; text: string; size: number; weight: number; align: "left" | "center" | "right"; max: number | null }
  | { op: "line"; x1: number; y1: number; x2: number; y2: number; width: number; dash: number[] }
  | { op: "rect"; x: number; y: number; w: number; h: number; width: number; dash: number[]; fill: "" | "black" | "white" }
  | { op: "poly"; points: [number, number][]; fill: "black" | "white" };

/** height = 紙の印字幅（576 ドット）、width = 紙を送る向きの長さ。プリンターへは 90 度回した画像で渡す */
export type SlipCanvas = { width: number; height: number; ops: SlipCanvasOp[] };

/** canvas があるのは絵の伝票（横型の領収書）。そのときは rows が空で、印刷データ（画像の XML）はブラウザが作る */
export type PrintSlip = { kind: SlipKind; title: string; columns: number; rows: SlipRow[]; canvas: SlipCanvas | null };

/** 概算伝票の 1 段（minutes = 0 は「現在のお会計」）。金額はサーバーの計算そのまま（per_person = 在席の人数で割ったお一人様の目安） */
export type EstimateTier = { minutes: number; planned_end_at: string | null; extended_entries: string[]; total: Money; per_person: Money; by_method: Partial<Record<RateMethod, Money>> };

export type PrintResponse = {
  slip: PrintSlip;
  epos_xml: string;
  printable: boolean;
  paper_width: 80 | 58;
  tiers?: EstimateTier[];
  issued_before?: boolean;
  proviso_default?: string;
  /** 領収書: 1 枚ごとの伝票（分けないときは 1 つ）と、その金額 */
  slips?: PrintSlip[];
  amounts?: Money[];
  /** 領収書: 「人数で割る」の人数（在席） */
  people?: number;
  no_date?: boolean;
};

// --- 経理（源泉所得税・freee） -------------------------------------------------
export type TaxPayer = {
  id: number;
  name: string;
  entity_type: "corporation" | "sole_proprietor";
  entity_type_label: string;
  corporate_number: string;
  representative_name: string;
  address: string;
  phone: string;
  tax_office_name: string;
  reference_number: string;
  payroll_due_special: boolean;
  fiscal_year_end_month: number;
  filing_method: "" | "freee" | "nta_corner";
  is_active: boolean;
  note: string;
  store_ids: number[];
};

export type AccountingAlert = {
  level: "overdue" | "soon" | "info";
  category: string;
  category_label: string;
  label: string;
  due_date: string;
  status: string;
  status_label: string;
  unpaid_total: Money;
  period_start: string;
};

export type AccountingOverview = {
  taxpayer: TaxPayer | null;
  taxpayers: TaxPayer[];
  stores: { id: number; name: string; taxpayer_id: number | null; withholding_enabled: boolean }[];
  alerts: AccountingAlert[];
  etax_links: { label: string; url: string }[];
  role: string;
  freee_live_enabled: boolean;
};

export type WithholdingTotals = {
  gross_total: Money;
  target_total?: Money;
  deduction_total?: Money;
  withheld_total: Money;
  adjustment_total: Money;
  tax_total: Money;
  people: number;
  payment_count: number;
  needs_review_count: number;
  needs_review_amount?: Money;
  noxia_salary_paid?: Money;
  noxia_salary_count?: number;
};

export type WithholdingRecordBrief = {
  id: number;
  store_name: string;
  employee_id: number;
  employee_name: string;
  paid_on: string;
  work_date: string | null;
  tax_category: string;
  status: string;
  status_label: string;
  review_reasons: string[];
  period_start: string | null;
  period_end: string | null;
  period_days: number;
  gross_amount: Money;
  target_amount: Money;
  deduction_applied: Money;
  withholding_amount: Money;
  other_deduction_amount: Money;
  net_amount: Money;
  rule_version: string;
  is_voided: boolean;
  calc_basis: { explanation?: string; reasons?: string[] };
};

export type WithholdingForm = {
  form: string;
  notice: string;
  taxpayer: { name: string; entity_type: string; address: string; phone: string; tax_office_name: string; reference_number: string };
  nendo: string;
  nendo_note: string;
  nouki: { label: string; code: string };
  rows: { code?: string; kind?: string; label: string; people: number; payment_amount: Money; tax: Money; people_note?: string }[];
  tekiyo: { label: string; amount: Money }[];
  penalty_note: string;
  total: Money;
  due_date: string;
  zero_tax_note?: string;
  warnings: string[];
};

export type WithholdingMonthView = {
  taxpayer_id: number;
  taxpayer_name: string;
  category: "hostess_fee" | "salary";
  category_label: string;
  period_start: string;
  period_end: string;
  label: string;
  due_date: string;
  days_to_due: number;
  special_due: boolean;
  status: string;
  status_label: string;
  month_id: number | null;
  confirmed_at: string | null;
  confirmed_by: string | null;
  advisor_note: string;
  advisor_checked_at: string | null;
  totals: WithholdingTotals;
  remitted_total: Money;
  unpaid_total: Money;
  snapshot_diff: Record<string, { before: string | undefined; after: string }>;
  by_store?: { store_id: number; store_name: string; people: number; count: number; gross: Money; target: Money; deduction: Money; withholding: Money }[];
  by_employee?: { employee_id: number; employee_name: string; count: number; gross: Money; target: Money; deduction: Money; withholding: Money; stores: string[] }[];
  needs_review?: WithholdingRecordBrief[];
  rows?: { kind: string; label: string; people: number; gross: Money; withholding: Money; count: number }[];
  entries?: { id: number; kind_label: string; paid_on: string; employee_name: string | null; gross_amount: Money; withholding_amount: Money; note: string; is_voided: boolean }[];
  adjustments?: { id: number; kind_label: string; applies_on: string; amount_delta: Money; reason: string; is_voided: boolean }[];
  remittances?: { id: number; paid_on: string; amount: Money; method_label: string; note: string; is_voided: boolean }[];
  form?: WithholdingForm;
  etax_links?: { label: string; url: string }[];
};

export type CastContract = {
  id: number;
  employee: number;
  employee_name: string;
  contract_type: "employment" | "outsourcing" | "other";
  contract_type_label: string;
  start_date: string;
  end_date: string | null;
  calc_period: "daily" | "weekly" | "semimonthly" | "monthly" | "unset";
  calc_period_label: string;
  payment_method: string;
  /** 日払い＋締め払い（mixed）の人の 1日の日払いの額 */
  daily_pay_amount: string | null;
  payment_note: string;
  tax_category: "salary" | "hostess_fee" | "undetermined";
  tax_category_label: string;
  tax_review_status: "unreviewed" | "confirmed" | "needs_review";
  tax_review_status_label: string;
  tax_reviewed_by_name: string | null;
  tax_reviewed_at: string | null;
  review_checklist: Record<string, boolean>;
  review_note: string;
  advisor_note: string;
  deductions: { code: string; label: string; calc: "percent" | "per_day" | "per_payment"; value: string }[];
  document_name: string;
  has_document: boolean;
  is_active: boolean;
};

export type Journal = {
  id: number;
  sync_key: string;
  source_type: string;
  store_name: string | null;
  issue_date: string;
  description: string;
  lines: { side: "debit" | "credit"; key: string; amount: Money; tax: string; memo: string }[];
  warnings: string[];
  revision: number;
  is_void: boolean;
  sync_id: number;
  sync_status: string;
  sync_status_label: string;
  freee_id: number | null;
  last_error: string;
};

export type FreeeStatus = {
  mode: "mock" | "live";
  status: "disconnected" | "connected" | "error";
  freee_company_id: number | null;
  freee_company_name: string;
  connected_at: string | null;
  sync_from: string | null;
  has_token: boolean;
  last_error: string;
  live_enabled: boolean;
  /** サーバーの freee 設定の状況（値は返らない） */
  setup?: { client_id: boolean; client_secret: boolean; redirect_uri: string; live_flag: boolean };
  sync_counts: Record<string, number>;
  result?: { sent: number; failed: number };
};
