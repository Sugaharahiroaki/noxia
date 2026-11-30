"use client";

/**
 * 「レシート取り込み」ボタン。押すとその場でカメラが開く（タブレット・スマホ。パソコンではファイル選択）。
 * 撮れたら登録画面（/receipts/new）へ進み、そこですぐ送信して AI が読み取る。カメラを閉じただけなら何も起きない。
 */
import { usePathname, useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { setPendingCapture, toCaptured } from "@/lib/pendingCapture";

export function ReceiptCameraButton({ className, style, children, title = "レシートを撮る" }: { className?: string; style?: React.CSSProperties; children: React.ReactNode; title?: string }) {
  const router = useRouter();
  const pathname = usePathname();
  const ref = useRef<HTMLInputElement>(null);
  const [busy, setBusy] = useState(false);

  async function pick(f: File | undefined) {
    if (!f) return;
    setBusy(true);
    try {
      setPendingCapture(await toCaptured(f));
      if (pathname !== "/receipts/new") router.push("/receipts/new");
    } finally {
      setBusy(false);
      if (ref.current) ref.current.value = ""; // 同じ写真をもう一度選べるように
    }
  }

  return (
    <>
      <input ref={ref} type="file" accept="image/*" capture="environment" hidden data-testid="receipt-camera-input" onChange={(e) => pick(e.target.files?.[0])} />
      <button type="button" className={className} style={style} disabled={busy} onClick={() => ref.current?.click()} aria-label={title} title={title}>
        {children}
      </button>
    </>
  );
}
