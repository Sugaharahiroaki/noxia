#!/usr/bin/env bash
# 領収書の AI 読取（Anthropic）を本番で使えるようにする。サーバーで 1 回だけ実行する（キーを替えるときも同じ）。
#
#   sudo bash set-ai-key.sh
#
# - API キーは画面に出さずに入力してもらい（打っても表示されない）、/srv/noxia/shared/.env の ANTHROPIC_API_KEY に書く。
#   コマンドの引数やログには残さない。
# - 書く前に、そのキーで Anthropic に接続できるかを確かめる（モデルの一覧を取るだけ。料金はかからない）。だめなら何も変えない。
# - RECEIPT_AI_PROVIDER を anthropic にし、元の .env は .env.bak-日時 に残す。backend と jobs（AI 読取を動かすジョブ）を再起動する。
# - このあと、各会社のオーナーが PC の「会計設定 → AI 読取」をオンにすると、撮った領収書を AI が読む。
set -euo pipefail

ENV=/srv/noxia/shared/.env
[[ $EUID -eq 0 ]] || { echo "sudo を付けて実行してください: sudo bash $0"; exit 1; }
[[ -f "$ENV" ]] || { echo "$ENV がありません（setup-server.sh を先に実行してください）"; exit 1; }

read -rsp "Anthropic の API キー（sk-ant- で始まる。入力しても画面には出ません）: " KEY
echo
KEY="$(printf '%s' "$KEY" | tr -d '[:space:]')"
if [[ ! "$KEY" =~ ^sk-ant-[A-Za-z0-9_-]+$ ]]; then
  echo "sk-ant- で始まるキーを入れてください（何も変えていません）"
  exit 1
fi

# キーはコマンドの引数に載せない（ps で見えないよう、curl の設定を標準入力で渡す）
code=$(printf 'header = "x-api-key: %s"\nheader = "anthropic-version: 2023-06-01"\n' "$KEY" |
  curl -s -o /dev/null -w "%{http_code}" --max-time 20 -K - https://api.anthropic.com/v1/models || true)
if [[ "$code" != "200" ]]; then
  echo "このキーでは Anthropic に接続できませんでした（HTTP ${code:-接続なし}）。キーを確かめてください（何も変えていません）"
  exit 1
fi
echo "キーで接続できることを確かめました"

cp -p "$ENV" "$ENV.bak-$(date +%Y%m%d%H%M%S)"
set_env() {
  if grep -q "^$1=" "$ENV"; then sed -i "s|^$1=.*|$1=$2|" "$ENV"; else echo "$1=$2" >> "$ENV"; fi
}
set_env RECEIPT_AI_PROVIDER anthropic
set_env ANTHROPIC_API_KEY "$KEY"
unset KEY
chown noxia:noxia "$ENV"
chmod 600 "$ENV"

systemctl restart noxia-backend noxia-jobs
sleep 2
for s in noxia-backend noxia-jobs; do
  printf '%-14s %s\n' "$s" "$(systemctl is-active "$s")"
done
echo
echo "設定しました（RECEIPT_AI_PROVIDER=anthropic・ANTHROPIC_API_KEY）。"
echo "次に、各会社のオーナーが PC の「会計設定 → AI 読取」をオンにしてください。オンにした会社から、撮った領収書を AI が読みます。"
