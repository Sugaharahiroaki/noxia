/**
 * 絵として印字する伝票（横型の領収書）を描く。
 *
 * 配置と文字・金額はサーバーが決める（slip.canvas の命令。画面では計算しない）。ここは命令どおりに描くだけ。
 * - 画面のプレビュー: 命令をそのまま（横向きのまま）描く。
 * - プリンター: 同じ絵を 90 度回して、紙の印字幅（80mm = 576 ドット、58mm = 420 ドット）に合わせた白黒の画像にし、
 *   ePOS-Print XML の <image>（1 ドット 1 ビット・左のドットが上位ビット・1 = 黒。行はバイト単位に切り上げ）で渡す。
 *   形式は Epson TM Print Assistant のサンプル（print_sample の <image width height color="color_1" mode="mono">）と同じ。
 *   データは 80mm で約 115KB（アプリの上限は約 750KB）。
 */
import type { SlipCanvas } from "./types";

const EPOS_NS = "http://www.epson-pos.com/schemas/2011/03/epos-print";
// iPad は Hiragino Sans、Windows は Yu Gothic / Meiryo（どれも無ければ端末の既定のゴシック体）
const FONT = '"Hiragino Sans", "Hiragino Kaku Gothic ProN", "Yu Gothic", "Meiryo", "Noto Sans JP", sans-serif';
// これより暗い点を黒で印字する（0〜255。文字のふちのぼかしを、細りすぎない程度に黒へ寄せる）
const BLACK_BELOW = 150;

/** 紙の印字幅（ドット。203dpi）: 80mm の紙 = 72.0mm = 576、58mm の紙 = 52.5mm = 420 */
export function printableDots(paperWidth: 80 | 58): number {
  return paperWidth === 58 ? 420 : 576;
}

/** 命令どおりに描く（座標は命令の単位のまま。拡大・回転は呼ぶ側が ctx に設定しておく） */
export function drawSlipCanvas(ctx: CanvasRenderingContext2D, c: SlipCanvas): void {
  const color = (fill: string) => (fill === "white" ? "#fff" : "#000");
  for (const op of c.ops) {
    if (op.op === "text") {
      ctx.font = `${op.weight} ${op.size}px ${FONT}`;
      ctx.textAlign = op.align;
      ctx.textBaseline = "alphabetic";
      ctx.fillStyle = "#000";
      if (op.max) ctx.fillText(op.text, op.x, op.y, op.max);
      else ctx.fillText(op.text, op.x, op.y);
    } else if (op.op === "line") {
      ctx.strokeStyle = "#000";
      ctx.lineWidth = op.width;
      ctx.setLineDash(op.dash);
      ctx.beginPath();
      ctx.moveTo(op.x1, op.y1);
      ctx.lineTo(op.x2, op.y2);
      ctx.stroke();
    } else if (op.op === "rect") {
      if (op.fill) {
        ctx.fillStyle = color(op.fill);
        ctx.fillRect(op.x, op.y, op.w, op.h);
      } else {
        ctx.strokeStyle = "#000";
        ctx.lineWidth = op.width;
        ctx.setLineDash(op.dash);
        ctx.strokeRect(op.x, op.y, op.w, op.h);
      }
    } else if (op.op === "poly") {
      ctx.fillStyle = color(op.fill);
      ctx.beginPath();
      op.points.forEach(([x, y], i) => (i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)));
      ctx.closePath();
      ctx.fill();
    }
  }
  ctx.setLineDash([]);
}

/** プリンターに渡す画像（90 度回して、紙の印字幅に合わせたもの）。幅 = 紙の印字ドット、高さ = 紙を送る長さ */
export function rotatedForPrinter(c: SlipCanvas, paperWidth: 80 | 58): HTMLCanvasElement {
  const dots = printableDots(paperWidth);
  const k = dots / c.height;
  const cv = document.createElement("canvas");
  cv.width = dots;
  cv.height = Math.round(c.width * k);
  const ctx = cv.getContext("2d");
  if (!ctx) throw new Error("canvas");
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, cv.width, cv.height);
  // 横向きの絵の左端が、紙の先頭（最初に出てくる側）になる向きに回す
  ctx.translate(dots, 0);
  ctx.rotate(Math.PI / 2);
  ctx.scale(k, k);
  drawSlipCanvas(ctx, c);
  return cv;
}

function base64(bytes: Uint8Array): string {
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

/** エプソンのアプリに 1 回で渡せる大きさ（URL エンコードしたあとの文字数。アプリの上限 約 750KB より少し小さくする） */
const MAX_PRINT_CHARS = 700_000;

/**
 * 絵の伝票（1 枚ずつカット）を、プリンターに渡す ePOS-Print XML にする。
 * 枚数が多くてアプリの上限を超えるときは、何回かに分ける（戻り値の 1 つが 1 回分）。
 */
export function slipCanvasEposXmls(canvases: SlipCanvas[], paperWidth: 80 | 58): string[] {
  const batches: string[][] = [];
  let size = 0;
  for (const c of canvases) {
    const part = slipCanvasPart(c, paperWidth);
    const n = encodeURIComponent(part).length;
    if (batches.length === 0 || size + n > MAX_PRINT_CHARS) {
      batches.push([]);
      size = 0;
    }
    batches[batches.length - 1].push(part);
    size += n;
  }
  return batches.map((parts) => `<epos-print xmlns="${EPOS_NS}">${parts.join("")}</epos-print>`);
}

/** 1 枚分（白黒の画像 → 用紙を送ってカット） */
function slipCanvasPart(c: SlipCanvas, paperWidth: 80 | 58): string {
  const cv = rotatedForPrinter(c, paperWidth);
  const ctx = cv.getContext("2d");
  if (!ctx) throw new Error("canvas");
  const { width, height } = cv;
  const px = ctx.getImageData(0, 0, width, height).data;
  const rowBytes = (width + 7) >> 3;
  const raster = new Uint8Array(rowBytes * height);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const i = (y * width + x) * 4;
      // 明るさ（0 = 黒）。白で塗ってから描いているので透明の点は無い
      const lum = (px[i] * 299 + px[i + 1] * 587 + px[i + 2] * 114) / 1000;
      if (lum < BLACK_BELOW) raster[y * rowBytes + (x >> 3)] |= 0x80 >> (x & 7);
    }
  }
  return `<image width="${width}" height="${height}" color="color_1" mode="mono">${base64(raster)}</image><feed line="3"/><cut type="feed"/>`;
}
