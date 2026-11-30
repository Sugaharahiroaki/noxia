/**
 * 「レシート取り込み」ボタンで撮った写真を、登録画面（/receipts/new）へ渡すための置き場。
 * ボタンを押した瞬間にカメラを開き、撮れたらここに置いて登録画面へ進む（登録画面は置いてあればすぐ送信して AI 読取を始める）。
 * 画面をまたいで 1 枚だけ持つ。受け取ったら空にする。
 */
import { downscaleImage, isPdf } from "@/lib/image";

export type CapturedFile = { file: File | Blob; name: string; previewUrl: string | null; isPdf: boolean; originalSize: number };

let pending: CapturedFile | null = null;
const listeners = new Set<() => void>();

/** 撮った（選んだ）ファイルを送れる形にする: 画像は長辺 2000px に縮小、PDF はそのまま。 */
export async function toCaptured(f: File): Promise<CapturedFile> {
  if (isPdf(f)) return { file: f, name: f.name, previewUrl: URL.createObjectURL(f), isPdf: true, originalSize: f.size };
  const small = await downscaleImage(f);
  return { file: small, name: small instanceof File ? small.name : f.name, previewUrl: URL.createObjectURL(small), isPdf: false, originalSize: f.size };
}

export function setPendingCapture(f: CapturedFile): void {
  pending = f;
  listeners.forEach((fn) => fn());
}

export function takePendingCapture(): CapturedFile | null {
  const f = pending;
  pending = null;
  return f;
}

/** 登録画面を開いたまま、もう一度ボタンで撮ったときの通知。 */
export function onPendingCapture(fn: () => void): () => void {
  listeners.add(fn);
  return () => {
    listeners.delete(fn);
  };
}
