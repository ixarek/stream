#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$ROOT_DIR/yadisk.env"

read -r -p "Логин Яндекса: " yadisk_user
read -r -s -p "Пароль приложения WebDAV: " yadisk_password
echo
read -r -p "Папка на Диске [Streams/Katherine-Ross]: " remote_dir
remote_dir="${remote_dir:-Streams/Katherine-Ross}"

if [[ -z "$yadisk_user" || -z "$yadisk_password" ]]; then
  echo "Логин и пароль приложения обязательны" >&2
  exit 1
fi

obscured_password="$(rclone obscure "$yadisk_password")"
unset yadisk_password

umask 077
temporary="$(mktemp "$ROOT_DIR/.yadisk.env.XXXXXX")"
trap 'rm -f "$temporary"' EXIT
{
  printf 'RCLONE_CONFIG_YADISK_TYPE=webdav\n'
  printf 'RCLONE_CONFIG_YADISK_URL=https://webdav.yandex.ru\n'
  printf 'RCLONE_CONFIG_YADISK_VENDOR=other\n'
  printf 'RCLONE_CONFIG_YADISK_USER=%q\n' "$yadisk_user"
  printf 'RCLONE_CONFIG_YADISK_PASS=%q\n' "$obscured_password"
  printf 'YADISK_REMOTE=yadisk\n'
  printf 'YADISK_REMOTE_DIR=%q\n' "$remote_dir"
} >"$temporary"
chmod 600 "$temporary"

echo "Проверяю подключение к Яндекс Диску..."
if ! ( set -a; source "$temporary"; set +a; timeout 45s rclone lsd yadisk: --max-depth 1 --retries 1 --contimeout 15s --timeout 30s >/dev/null 2>&1 ); then
  echo "Не удалось подключиться. Проверьте логин, пароль приложения WebDAV и доступность WebDAV в тарифе Яндекс 360." >&2
  echo "Предыдущие настройки сохранены без изменений." >&2
  exit 1
fi
mv "$temporary" "$ENV_FILE"
trap - EXIT
systemctl --user daemon-reload
systemctl --user enable yadisk-uploader.service >/dev/null
systemctl --user restart yadisk-uploader.service
if systemctl --user is-active --quiet yadisk-uploader.service; then
  echo "Подключение к Яндекс Диску успешно. Выгрузчик запущен; папка: $remote_dir"
else
  echo "Подключение проверено, но служба выгрузки не запустилась. Проверьте: systemctl --user status yadisk-uploader.service" >&2
  exit 1
fi
