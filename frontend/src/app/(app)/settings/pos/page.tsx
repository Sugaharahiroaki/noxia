import { redirect } from "next/navigation";

/** 以前の「POS 設定」。設定は「店舗設定」1 画面にまとめたので、そこへ転送する（古いブックマーク用） */
export default function Page() {
  redirect("/settings/store?s=tables");
}
