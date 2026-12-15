"use client";

import Link from "next/link";
import { useState } from "react";
import { api, ApiError, errorMessage, newIdempotencyKey } from "@/lib/api";
import { useSession } from "@/lib/session";
import { useTabletMenu } from "@/lib/tablet";
import { PinPad } from "./PinPad";

/**
 * タブレットの鍵付きの画面（権限の表でチェックしていない画面）。会計の取消と同じ 4 桁の暗証番号を入れると開く。
 * 開けた鍵は session に持ち、その画面にいるあいだだけ API に付ける（画面を移ると捨てる = 開くたびに暗証番号）。
 * 開ける会社はサーバーで決める（apps/core/tablet.py の UNLOCK_BY_COMPANY）。
 */
export function TabletLock({ screen, label, compact }: { screen: string; label: string; compact?: boolean }) {
  const { setUnlock, can } = useSession();
  const tabletMenu = useTabletMenu();
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  const [resetKey, setResetKey] = useState(0);
  const stopped = err instanceof ApiError && err.code === "void_pin_locked";

  async function submit(pin: string) {
    setBusy(true);
    setErr(null);
    try {
      const r = await api<{ token: string; caps: string[] }>("/api/store/tablet/unlock", { method: "POST", body: { pin, screen, label }, idempotencyKey: newIdempotencyKey() });
      setUnlock({ key: screen, token: r.token, caps: r.caps });
    } catch (e) {
      setErr(e);
      setResetKey((k) => k + 1);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={`flex justify-center ${compact ? "p-2" : "p-4"}`} data-testid="tablet-lock">
      <div className="card w-full space-y-3" style={{ maxWidth: 420 }}>
        <h1 className="text-xl font-bold text-center">🔒 {label}</h1>
        <p className="text-sm text-center" style={{ color: "var(--color-muted)" }}>
          この画面は鍵がかかっています。会計の取消と同じ 4 桁の暗証番号を入れると開きます。ほかの画面に移ると、また鍵がかかります。
        </p>
        <PinPad onComplete={submit} disabled={busy || stopped} resetKey={resetKey} />
        {busy && <p className="text-center text-sm">確かめています…</p>}
        {err ? (
          <p className="text-center font-semibold" role="alert" style={{ color: "var(--color-danger)" }}>
            {errorMessage(err)}
          </p>
        ) : null}
        {!compact && can("floor.operate") && tabletMenu.allows("/floor") && (
          <Link href="/floor" className="btn w-full">
            ← 卓一覧へ戻る
          </Link>
        )}
      </div>
    </div>
  );
}
