#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$ROOT_DIR/yadisk.env"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Сначала выполни ./configure_yadisk.sh" >&2
  exit 1
fi

read -r -s -p "OAuth-токен Яндекс Диска: " oauth_token
echo
oauth_token="${oauth_token//$'\r'/}"
if [[ ! "$oauth_token" =~ ^y0_[A-Za-z0-9_-]+$ ]]; then
  echo "Некорректный токен: ожидается строка вида y0_... без пробелов" >&2
  exit 1
fi

temporary="$(mktemp "$ROOT_DIR/.yadisk.env.XXXXXX")"
trap 'rm -f "$temporary"' EXIT
grep -v '^YANDEX_DISK_OAUTH_TOKEN=' "$ENV_FILE" >"$temporary"
printf 'YANDEX_DISK_OAUTH_TOKEN=%q\n' "$oauth_token" >>"$temporary"
unset oauth_token
chmod 600 "$temporary"
mv "$temporary" "$ENV_FILE"
trap - EXIT

systemctl --user restart yadisk-uploader.service
echo "REST API включён. Проверка: systemctl --user status yadisk-uploader.service"
