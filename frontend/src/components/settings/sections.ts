/**
 * 店舗設定（1 画面）の左に並べる項目。設定はここに全部まとめる（PC もタブレットも同じ画面）。
 * - group: 左の見出し。label: 項目名。sub: 項目名の下の小さい説明。keywords: 「設定を探す」で当てる言葉。
 * - anyCaps: 店舗設定を見る権限（settings.view）のほかに要る権限（どれか 1 つ）。
 * - tabletKeys: タブレット用アカウントで出す条件。権限の表「タブレットに出す画面」の設定の行（以前の 4 画面の URL がそのままキー）の
 *   どれかにチェックがあれば出す。空ならタブレットには出さない。
 */
export type HubGroup = "営業の決まり" | "メニュー・料金" | "スタッフ" | "レジ・表示" | "機器" | "権限";

export type HubSection = {
  key: string;
  label: string;
  sub?: string;
  group: HubGroup;
  keywords: string;
  anyCaps?: string[];
  tabletKeys: string[];
};

export const SETTINGS_HREF = "/settings/store";
export const HUB_GROUPS: HubGroup[] = ["営業の決まり", "メニュー・料金", "スタッフ", "レジ・表示", "機器", "権限"];

const POS = "/settings/pos";
const PRICING = "/settings/pricing";
const STORE = "/settings/store";
const REPORTS = "/settings/reports";

export const HUB_SECTIONS: HubSection[] = [
  { key: "hours", label: "営業日・レジ", sub: "切替時刻・釣銭・ツケ", group: "営業の決まり", keywords: "営業日 切替時刻 釣銭準備金 ツケ 未収 売掛 設定メモ", tabletKeys: [STORE] },
  { key: "table-time", label: "卓の時間・アラート", sub: "合流・5分単位・お知らせ", group: "営業の決まり", keywords: "卓 時間 残り時間 合流 途中 開始時刻 5分 単位 切り上げ 切り捨て アラート アラーム 終了 10分前", tabletKeys: [STORE, POS] },
  { key: "pricing", label: "料金計算", sub: "サービス料・税・丸め・カード手数料", group: "営業の決まり", keywords: "サービス料 TAX 消費税 税率 内税 税込 端数 丸め 四捨五入 カード 手数料 刻み 1人 1組", tabletKeys: [STORE, POS] },
  { key: "void-pin", label: "会計の取消", sub: "暗証番号", group: "営業の決まり", keywords: "会計 取消 取り消し 暗証番号 PIN", tabletKeys: [STORE] },
  { key: "rent", label: "家賃", sub: "月次損益に入れる月額", group: "営業の決まり", keywords: "家賃 賃料 地代 月額 損益 利益 固定費 経費", anyCaps: ["accounting.view"], tabletKeys: [] },

  { key: "tables", label: "テーブル", group: "メニュー・料金", keywords: "卓 テーブル 定員 区分 BOX カウンター 色", tabletKeys: [POS, STORE] },
  { key: "courses", label: "セット構成", sub: "料金・時間・延長・チャージ", group: "メニュー・料金", keywords: "セット コース 料金 時間 延長 チャージ 無制限 サービス料なし 税率", tabletKeys: [POS, PRICING] },
  { key: "categories", label: "カテゴリー", group: "メニュー・料金", keywords: "カテゴリー カテゴリ 種別 ドリンク ボトル フード", tabletKeys: [POS] },
  { key: "products", label: "商品", group: "メニュー・料金", keywords: "商品 メニュー 価格 値段 略称 ボトルキープ バック", tabletKeys: [POS] },
  { key: "tags", label: "タグ", group: "メニュー・料金", keywords: "タグ 色 ホール 表示", tabletKeys: [POS] },
  { key: "fees", label: "呼び・同伴・指名", sub: "料金・バック", group: "メニュー・料金", keywords: "呼び 同伴 本指名 場内指名 指名料 席移動 卓移動 キャッチ バック", tabletKeys: [POS, PRICING] },
  { key: "unlimited", label: "無制限への変更", sub: "変更料金", group: "メニュー・料金", keywords: "無制限 変更 料金 差額 固定額 延長後", tabletKeys: [PRICING] },

  { key: "wage-time", label: "勤怠・時給の計算", sub: "分給・5分・15分単位", group: "スタッフ", keywords: "時給 分給 勤怠 出勤 退勤 5分 15分 30分 単位 切り上げ 切り捨て 勤務時間", tabletKeys: [STORE, PRICING] },
  { key: "payout", label: "日払い・控除", sub: "源泉・お渡しの額・備品代", group: "スタッフ", keywords: "日払い お渡し 源泉 所得税 控除 備品代 厚生費 月末 締め払い 端数 切り捨て 10円", tabletKeys: [STORE] },
  { key: "backs", label: "バック設定（詳しく）", sub: "共通・個人別のルール", group: "スタッフ", keywords: "バック ルール 個人別 店舗共通 確定 タイミング 割合 固定額", tabletKeys: [PRICING] },

  { key: "cash-items", label: "入出金項目", group: "レジ・表示", keywords: "入金 出金 項目 両替 立替 粗利 レジ", tabletKeys: [REPORTS] },
  { key: "terms", label: "名称変更", sub: "お店の呼び方に言い換え", group: "レジ・表示", keywords: "名称 用語 言い換え 呼び方 表示名", tabletKeys: [REPORTS] },

  { key: "printer", label: "プリンター", group: "機器", keywords: "プリンター レシート 領収書 印刷 エプソン 登録番号", tabletKeys: [POS, STORE] },
  { key: "terminal", label: "カード端末", group: "機器", keywords: "カード 端末 決済 Square スクエア ターミナル", tabletKeys: [STORE] },

  { key: "roles", label: "権限", sub: "オーナーとタブレット", group: "権限", keywords: "権限 タブレット 画面 操作 許可", tabletKeys: [STORE] },
  { key: "tablet", label: "タブレット", sub: "タブレット用アカウント", group: "権限", keywords: "タブレット アカウント パスワード ログイン", tabletKeys: [] },
  { key: "audit", label: "操作履歴", group: "権限", keywords: "操作履歴 履歴 監査 ログ", anyCaps: ["audit.view"], tabletKeys: [STORE] },
];

/** 以前の設定画面の URL → まとめたあとの項目。古いブックマーク・メニューから来ても同じ所に着く */
export const LEGACY_SETTINGS_SECTION: Record<string, string> = {
  "/settings/pos": "tables",
  "/settings/pricing": "courses",
  "/settings/reports": "cash-items",
};

export function settingsHref(sectionKey?: string): string {
  return sectionKey ? `${SETTINGS_HREF}?s=${sectionKey}` : SETTINGS_HREF;
}
