"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, setStoreIdGetter, setUnlockTokenGetter } from "./api";
import type { Me, StoreInfo } from "./types";

const STORE_KEY = "yorumiru.storeId";

/**
 * タブレットの鍵付きの画面を暗証番号で開けている状態（lib/tablet.ts・components/TabletLock.tsx）。
 * key = 開けた画面（URL。店舗設定の項目は /settings/store?s=項目）。その画面にいるあいだだけ持ち、移ったら捨てる。
 */
export type TabletUnlock = { key: string; token: string; caps: string[] };

type SessionState = {
  me: Me | null;
  loading: boolean;
  store: StoreInfo | null;
  storeEpoch: number;
  refresh: () => Promise<Me | null>;
  setStore: (id: number | null) => Promise<void>;
  logout: () => Promise<void>;
  /** 権限があるか。鍵付きの画面を開けているあいだは、開けたときの操作（オーナーと同じ）で答える */
  can: (...caps: string[]) => boolean;
  /** 鍵を開ける前の権限（タブレットの表で決めた操作）。鍵付きかどうかの判定に使う */
  baseCan: (...caps: string[]) => boolean;
  unlock: TabletUnlock | null;
  setUnlock: (u: TabletUnlock | null) => void;
};

const SessionContext = createContext<SessionState | null>(null);

export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [loading, setLoading] = useState(true);
  const [storeId, setStoreId] = useState<number | null>(null);
  const [storeEpoch, setStoreEpoch] = useState(0);
  const storeIdRef = useRef<number | null>(null);
  storeIdRef.current = storeId;
  const [unlock, setUnlockState] = useState<TabletUnlock | null>(null);
  const unlockRef = useRef<TabletUnlock | null>(null);
  const setUnlock = useCallback((u: TabletUnlock | null) => {
    // 送る鍵はすぐに切り替える（画面の描画を待たずに、次の API から付け外しする）
    unlockRef.current = u;
    setUnlockState(u);
  }, []);

  useEffect(() => {
    setStoreIdGetter(() => storeIdRef.current);
    setUnlockTokenGetter(() => unlockRef.current?.token ?? null);
  }, []);

  const refresh = useCallback(async (): Promise<Me | null> => {
    try {
      const data = await api<Me>("/api/auth/me", { storeId: "none" });
      if (!data.user) {
        setMe(null);
        setStoreId(null);
        return null;
      }
      setMe(data);
      let sid: number | null = null;
      try {
        const saved = localStorage.getItem(STORE_KEY);
        if (saved && data.stores.some((s) => s.id === Number(saved))) sid = Number(saved);
      } catch {
        /* ignore */
      }
      if (sid === null && data.stores.length === 1) sid = data.stores[0].id;
      setStoreId(sid);
      return data;
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) {
        setMe(null);
        setStoreId(null);
        return null;
      }
      throw e;
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh().catch(() => setLoading(false));
    const onAuth = () => {
      setUnlock(null);
      setMe(null);
      setStoreId(null);
    };
    const onLocked = () => setUnlock(null);
    window.addEventListener("yorumiru:auth-required", onAuth);
    window.addEventListener("yorumiru:tablet-locked", onLocked);
    return () => {
      window.removeEventListener("yorumiru:auth-required", onAuth);
      window.removeEventListener("yorumiru:tablet-locked", onLocked);
    };
  }, [refresh, setUnlock]);

  const setStore = useCallback(async (id: number | null) => {
    setUnlock(null);
    if (id !== null) {
      await api("/api/auth/select-store", { method: "POST", body: { store_id: id }, storeId: "none" });
    }
    try {
      if (id === null) localStorage.removeItem(STORE_KEY);
      else localStorage.setItem(STORE_KEY, String(id));
    } catch {
      /* ignore */
    }
    setStoreId(id);
    // 店舗切替時に前の店舗の画面情報を残さないため、配下を再マウントする
    setStoreEpoch((n) => n + 1);
  }, [setUnlock]);

  const logout = useCallback(async () => {
    setUnlock(null);
    try {
      await api("/api/auth/logout", { method: "POST", storeId: "none" });
    } finally {
      setMe(null);
      setStoreId(null);
      try {
        localStorage.removeItem(STORE_KEY);
      } catch {
        /* ignore */
      }
    }
  }, [setUnlock]);

  const store = useMemo(() => me?.stores.find((s) => s.id === storeId) ?? null, [me, storeId]);

  const baseCan = useCallback((...caps: string[]) => !!store && caps.every((c) => store.caps.includes(c)), [store]);
  const can = useCallback(
    (...caps: string[]) => (unlock && store?.is_tablet ? caps.every((c) => unlock.caps.includes(c)) : baseCan(...caps)),
    [unlock, store, baseCan],
  );

  const value: SessionState = {
    me,
    loading,
    store,
    storeEpoch,
    refresh,
    setStore,
    logout,
    can,
    baseCan,
    unlock,
    setUnlock,
  };

  return (
    <SessionContext.Provider value={value}>
      {children}
    </SessionContext.Provider>
  );
}

export function useSession(): SessionState {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error("SessionProvider が必要です");
  return ctx;
}
