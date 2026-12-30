"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { RequireCaps } from "@/components/common";
import { DesignationSettings } from "@/components/DesignationSettings";
import { PrinterSettingsTab } from "@/components/PrinterSettings";
import { AuditTab } from "@/components/settings/AuditLog";
import { BacksTab } from "@/components/settings/BackRules";
import { CashItemsCard, TermsCard } from "@/components/settings/CashItemsTerms";
import { MASTER_SECTIONS, MasterEditor, type Ctx } from "@/components/settings/MasterEditor";
import { RentPane } from "@/components/settings/RentPane";
import { HUB_GROUPS, HUB_SECTIONS, SETTINGS_HREF, settingsHref, type HubSection } from "@/components/settings/sections";
import {
  BackTimingCard,
  HOURS_FORM,
  PANE,
  PRICING_FORM,
  PayoutPane,
  ScrollPane,
  SettingsFormPane,
  TABLE_TIME_FORM,
  UnlimitedPane,
  VoidPinSection,
  WAGE_TIME_FORM,
  WageTimeNotes,
} from "@/components/settings/SettingsPanes";
import { TabletLock } from "@/components/TabletLock";
import { TabletPermissionsTab, TabletSettingsTab } from "@/components/TabletSettings";
import { TerminalSettingsTab } from "@/components/TerminalSettings";
import { useToast } from "@/components/Toast";
import { ConfirmDialog, Empty, Spinner, type SaveState } from "@/components/ui";
import { errorMessage } from "@/lib/api";
import { useSession } from "@/lib/session";
import { useTabletMenu } from "@/lib/tablet";
import type { Category } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";

/**
 * 店舗設定（PC もタブレットも同じ 1 画面）: 左＝設定項目（分類ごと・探せる）｜右＝その項目の中身。
 * 以前の「店舗設定・権限」「時給・バック・料金」「入出金項目・名称変更」「POS 設定」をここにまとめた（古い URL はここへ転送する）。
 * 卓・セット構成・料金計算・プリンター・指名は、2 か所にあったものを 1 つにした。
 * 開く項目は URL の ?s=（項目のキー）で決まる。読むのは settings.view、書くのは項目ごとの権限（settings.edit・catalog.edit・backs.rules.edit）。
 * タブレット用アカウントには、権限の表でチェックした分の項目だけを出す（components/settings/sections.ts の tabletKeys）。
 * 鍵付きの画面を開ける会社のタブレットは、チェックのない項目も 🔒 付きで出し、選ぶと暗証番号を聞く（項目ごと。ほかの項目に移るとまた鍵）。
 */
export default function StoreSettingsPage() {
  return (
    <RequireCaps caps={["settings.view"]}>
      <Suspense fallback={<Spinner />}>
        <Hub />
      </Suspense>
    </RequireCaps>
  );
}

const RELATED: { href: string; label: string; anyCaps: string[] }[] = [
  { href: "/employees", label: "従業員管理（時給・ログイン）", anyCaps: ["employees.view"] },
  { href: "/inventory", label: "商品・在庫・棚卸し", anyCaps: ["inventory.view"] },
  { href: "/accounting/contracts", label: "キャスト契約・税務区分", anyCaps: ["contracts.edit", "tax.view"] },
  { href: "/accounting/settings", label: "会計設定", anyCaps: ["accounting.settings", "tax.view"] },
];

function Hub() {
  const { can, baseCan, store, unlock, setUnlock } = useSession();
  const tabletMenu = useTabletMenu();
  const router = useRouter();
  const params = useSearchParams();
  const toast = useToast();
  const [q, setQ] = useState("");
  // 保存していない変更がある項目から移るときは、先に確かめる
  const dirty = useRef(false);
  const onDirty = useCallback((d: boolean) => {
    dirty.current = d;
  }, []);
  const [pending, setPending] = useState<string | null>(null);
  const categories = useLoad<Category[]>("/api/store/categories");
  const ctx: Ctx = { categories: categories.data ?? [] };

  // 表で出せる項目（鍵を開ける前の権限で決める）。鍵付きの画面を開ける会社のタブレットは、表にない項目も 🔒 付きで出す
  // （タブレット用アカウントの項目は会社オーナーだけが使うので出さない）。店舗設定ごと鍵で開けたとき（hubOpen）は全部開いている
  const freeOf = (s: HubSection) => (!s.anyCaps || s.anyCaps.some((c) => baseCan(c))) && (!tabletMenu.tablet || s.tabletKeys.some((k) => tabletMenu.keys.includes(k)));
  const unlockCan = (c: string) => (store?.unlock_caps ?? []).includes(c);
  const hubOpen = unlock?.key === SETTINGS_HREF;
  const lockedOf = (s: HubSection) => tabletMenu.unlockable && !hubOpen && !freeOf(s) && unlock?.key !== settingsHref(s.key);
  const sections = HUB_SECTIONS.filter((s) => freeOf(s) || (tabletMenu.unlockable && s.tabletKeys.length > 0 && (!s.anyCaps || s.anyCaps.some(unlockCan))));
  const section = sections.find((s) => s.key === params.get("s")) ?? sections.find((s) => !lockedOf(s)) ?? sections[0];
  // 項目ごとに開けた鍵は、ほかの項目に移ったら捨てる（開くたびに暗証番号）
  const sectionKey = section?.key;
  useEffect(() => {
    if (unlock && unlock.key.startsWith(`${SETTINGS_HREF}?`) && unlock.key !== settingsHref(sectionKey)) setUnlock(null);
  }, [sectionKey, unlock, setUnlock]);
  const word = q.trim();
  const shown = word ? sections.filter((s) => `${s.label} ${s.sub ?? ""} ${s.keywords} ${s.group}`.includes(word)) : sections;
  const related = RELATED.filter((r) => r.anyCaps.some((c) => can(c)) && tabletMenu.allows(r.href));

  function move(key: string) {
    dirty.current = false;
    setPending(null);
    router.replace(settingsHref(key), { scroll: false });
  }
  function go(key: string) {
    if (key === section?.key) return;
    if (dirty.current) setPending(key);
    else move(key);
  }
  // 部品が自分で保存するもの（バック設定など）の結果は、通知で知らせる
  const setSave = useCallback(
    (s: SaveState) => {
      if (s.kind === "saved") toast.show({ message: s.label ?? "保存しました" });
      if (s.kind === "error") toast.show({ message: errorMessage(s.error), tone: "error" });
    },
    [toast],
  );

  if (!section) return <Empty>このアカウントで開ける設定はありません。</Empty>;
  const bar = can("floor.operate") ? "var(--pos-bar-h)" : "var(--app-bar-h)";

  return (
    <div className="flex flex-col gap-2" style={{ height: `calc(100dvh - ${bar} - 34px)`, minHeight: 420 }}>
      <div className="flex items-center gap-3">
        <h1 className="text-2xl font-bold whitespace-nowrap">店舗設定</h1>
        <span className="text-sm min-w-0" style={{ color: "var(--color-muted)" }}>
          {store?.name}。設定はここにまとめてあります。変更は次の新しい伝票・注文から反映され、確定済みの明細の単価やバックは変わりません。
        </span>
        {can("floor.operate") && tabletMenu.allows("/floor") && (
          <Link href="/floor" className="btn btn-sm ml-auto whitespace-nowrap">
            ← ホールへ
          </Link>
        )}
      </div>
      <div className="grid gap-2 flex-1 min-h-0" style={{ gridTemplateColumns: "236px minmax(0, 1fr)" }}>
        <nav className="flex flex-col min-h-0" style={PANE} aria-label="設定項目">
          <h2 className="pos-bar px-3 py-1.5 font-bold text-base rounded-t-[12px]">設定項目</h2>
          <div className="p-1.5 pb-0">
            <input className="input" style={{ minHeight: 44 }} value={q} onChange={(e) => setQ(e.target.value)} placeholder="設定を探す" aria-label="設定を探す" type="search" />
          </div>
          <div className="flex-1 overflow-y-auto p-1.5 space-y-1">
            {shown.length === 0 && <Empty>「{word}」に合う設定は見つかりません。</Empty>}
            {HUB_GROUPS.map((g) => {
              const items = shown.filter((s) => s.group === g);
              if (!items.length) return null;
              return (
                <div key={g} role="group" aria-label={g} className="space-y-1">
                  <div className="text-xs font-bold px-1 pt-2" style={{ color: "var(--color-muted)" }}>
                    {g}
                  </div>
                  {items.map((s) => (
                    <NavButton key={s.key} section={s} on={s.key === section.key} locked={lockedOf(s)} onClick={() => go(s.key)} />
                  ))}
                </div>
              );
            })}
            {!word && related.length > 0 && (
              <div className="space-y-1 pt-2">
                <div className="text-xs font-bold px-1" style={{ color: "var(--color-muted)" }}>
                  関連する画面
                </div>
                {related.map((r) => (
                  <Link key={r.href} href={r.href} className="btn btn-sm w-full" style={{ justifyContent: "flex-start" }}>
                    {r.label} →
                  </Link>
                ))}
              </div>
            )}
          </div>
        </nav>
        {lockedOf(section) ? (
          <div className="overflow-y-auto" style={PANE}>
            <TabletLock compact screen={settingsHref(section.key)} label={`店舗設定: ${section.label}`} />
          </div>
        ) : (
          <SectionBody key={section.key} section={section} ctx={ctx} onCategoriesChanged={() => categories.reload()} onDirty={onDirty} setSave={setSave} />
        )}
      </div>
      {pending && (
        <ConfirmDialog title="保存していない変更があります" confirmLabel="保存せずに移る" danger onCancel={() => setPending(null)} onConfirm={() => move(pending)}>
          <p>
            「{section.label}」で入れた変更は、まだ保存していません。保存するときは「キャンセル」で戻って「決定」を押してください。
          </p>
        </ConfirmDialog>
      )}
    </div>
  );
}

function NavButton({ section, on, locked, onClick }: { section: HubSection; on: boolean; locked?: boolean; onClick: () => void }) {
  return (
    <button
      className={`w-full rounded-xl px-2 py-1 text-left ${on ? "pos-selected" : ""}`}
      style={{ minHeight: 46, ...(on ? {} : { background: "var(--color-panel2)", border: "1px solid var(--color-border)" }) }}
      onClick={onClick}
      aria-current={on ? "page" : undefined}
    >
      <span className="block font-bold leading-tight">
        {section.label}
        {locked && (
          <span className="ml-1" aria-label="（暗証番号）">
            🔒
          </span>
        )}
      </span>
      {section.sub && (
        <span className="block text-xs leading-tight truncate" style={{ opacity: 0.75 }}>
          {section.sub}
        </span>
      )}
    </button>
  );
}

function SectionBody({
  section,
  ctx,
  onCategoriesChanged,
  onDirty,
  setSave,
}: {
  section: HubSection;
  ctx: Ctx;
  onCategoriesChanged: () => void;
  onDirty: (dirty: boolean) => void;
  setSave: (s: SaveState) => void;
}) {
  const { can } = useSession();
  const master = MASTER_SECTIONS.find((m) => m.key === section.key);
  if (master) return <MasterEditor section={master} ctx={ctx} onCategoriesChanged={onCategoriesChanged} pane={PANE} />;
  switch (section.key) {
    case "hours":
      return <SettingsFormPane def={HOURS_FORM} onDirty={onDirty} />;
    case "table-time":
      return <SettingsFormPane def={TABLE_TIME_FORM} onDirty={onDirty} />;
    case "pricing":
      return <SettingsFormPane def={PRICING_FORM} onDirty={onDirty} />;
    case "void-pin":
      return (
        <ScrollPane label="会計の取消">
          <VoidPinSection />
        </ScrollPane>
      );
    case "rent":
      return <RentPane onDirty={onDirty} />;
    case "fees":
      return <DesignationSettings variant="pane" title="呼び・同伴・指名（料金・バック）" />;
    case "unlimited":
      return <UnlimitedPane onDirty={onDirty} />;
    case "wage-time":
      return <SettingsFormPane def={WAGE_TIME_FORM} onDirty={onDirty} after={<WageTimeNotes />} />;
    case "payout":
      return <PayoutPane onDirty={onDirty} />;
    case "backs":
      return (
        <ScrollPane label="バック設定">
          <BackTimingCard onDirty={onDirty} />
          {can("backs.rules.view") ? <BacksTab canEdit={can("backs.rules.edit")} setSave={setSave} /> : <Empty>バックのルールを見る権限がありません。</Empty>}
        </ScrollPane>
      );
    case "cash-items":
      return (
        <ScrollPane label="入出金項目の設定">
          <CashItemsCard />
        </ScrollPane>
      );
    case "terms":
      return (
        <ScrollPane label="名称変更の設定">
          <TermsCard />
        </ScrollPane>
      );
    case "printer":
      return (
        <ScrollPane label="プリンターの設定">
          <PrinterSettingsTab />
        </ScrollPane>
      );
    case "terminal":
      return (
        <ScrollPane label="カード端末の設定">
          <TerminalSettingsTab />
        </ScrollPane>
      );
    case "roles":
      return (
        <ScrollPane label="権限の表">
          <TabletPermissionsTab />
        </ScrollPane>
      );
    case "tablet":
      return (
        <ScrollPane label="タブレット用アカウント">
          <TabletSettingsTab />
        </ScrollPane>
      );
    case "audit":
      return (
        <ScrollPane label="操作履歴の一覧">
          <AuditTab />
        </ScrollPane>
      );
    default:
      return <Empty>この項目は開けません。</Empty>;
  }
}
