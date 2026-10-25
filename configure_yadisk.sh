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
{
  printf 'RCLONE_CONFIG_YADISK_TYPE=webdav\n'
  printf 'RCLONE_CONFIG_YADISK_URL=https://webdav.yandex.ru\n'
  printf 'RCLONE_CONFIG_YADISK_VENDOR=other\n'
  printf 'RCLONE_CONFIG_YADISK_USER=%q\n' "$yadisk_user"
  printf 'RCLONE_CONFIG_YADISK_PASS=%q\n' "$obscured_password"
  printf 'YADISK_REMOTE=yadisk\n'
  printf 'YADISK_REMOTE_DIR=%q\n' "$remote_dir"
} >"$ENV_FILE"
chmod 600 "$ENV_FILE"

systemctl --user daemon-reload
systemctl --user enable --now yadisk-uploader.service
systemctl --user restart yadisk-uploader.service
echo "Настройка сохранена. Проверка: systemctl --user status yadisk-uploader.service"
