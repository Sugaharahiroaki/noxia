"use client";

import { useMemo } from "react";
import { useSession } from "./session";

/**
 * 店舗タブレット用アカウントの画面の出し分け。
 * - is_tablet のアカウントは、店舗設定「権限」のタブレットの列でチェックした画面（tablet_menu のキー = URL）だけをメニューに出し、
 *   それ以外の URL を開いたら卓一覧へ戻す。経理の画面はパソコンだけ。
 * - これは画面の出し分け。できる操作（API の権限）は同じ表の「タブレットでできる操作」で決まり、サーバーが caps に入れて返す。
 * - 鍵付きの画面（unlockable。会社ごとにサーバーで決める）: 表にない画面もメニューに 🔒 付きで出し、開くと暗証番号を聞く
 *   （components/TabletLock.tsx）。開けた画面にいるあいだだけオーナーと同じ操作になり、画面を移るとまた鍵がかかる。
 */
/** キーを許可したときに、いっしょに開けるようにする画面（卓一覧 → 卓詳細・注文・会計 など） */
const IMPLIED: Record<string, string[]> = {
  // 会計のあとの「手書き領収書の金額」（/checkouts/[id]/handwrite）で、領収書を渡した記録も付ける
  "/floor": ["/visits", "/checkouts"],
  "/visits/new": ["/visits"],
  "/sales": ["/checkouts"],
  "/receipts": ["/receipts"],
};
/**
 * 設定は「店舗設定」1 画面（/settings/store）にまとめた。権限の表の設定の行（以前の 4 画面の URL がそのままキー）の
 * どれか 1 つでもチェックがあれば店舗設定を開ける。中に出す項目はチェックした分だけ（components/settings/sections.ts）。
 */
export const SETTINGS_KEYS = ["/settings/pos", "/settings/pricing", "/settings/store", "/settings/reports"];
/** 常に開ける（ログイン・店舗選択） */
const ALWAYS = ["/", "/login", "/select-store", "/invite"];

export type TabletMenu = {
  /** タブレット用アカウントか */
  tablet: boolean;
  /** 表にない画面も、暗証番号（会計の取消と同じ）で開けるか */
  unlockable: boolean;
  keys: string[];
  /** メニューの項目（URL）を出すか */
  allows: (href: string) => boolean;
  /** 店舗設定（1 画面）を開けるか。タブレットは、設定の行のどれかにチェックがあるとき */
  allowsSettings: boolean;
  /** その URL を開いてよいか */
  allowsPath: (pathname: string) => boolean;
};

export function useTabletMenu(): TabletMenu {
  const { store } = useSession();
  const tablet = !!store?.is_tablet;
  const joined = (store?.tablet_menu ?? []).join("|");
  const unlockable = tablet && !!store?.tablet_unlock;
  return useMemo(() => {
    const keys = joined ? joined.split("|") : [];
    const settings = keys.some((k) => SETTINGS_KEYS.includes(k));
    const prefixes = [...keys.flatMap((k) => [k, ...(IMPLIED[k] ?? [])]), ...(settings ? SETTINGS_KEYS : [])];
    const hit = (pathname: string, p: string) => pathname === p || pathname.startsWith(`${p}/`);
    return {
      tablet,
      unlockable,
      keys,
      allows: (href: string) => !tablet || keys.includes(href),
      allowsSettings: !tablet || settings,
      allowsPath: (pathname: string) => !tablet || ALWAYS.includes(pathname) || prefixes.some((p) => hit(pathname, p)),
    };
  }, [tablet, unlockable, joined]);
}
