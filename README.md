# stream — headless-рекордер трансляций

Демон для VPS без GUI: ждёт, пока источник выйдет в эфир, пишет его сегментами
через `ffmpeg -c copy` (без перекодирования), переподключается при обрыве и
следит, чтобы записи никогда не забили диск.

**Область применения:** источники, которые принадлежат тебе или запись которых
явно разрешена — свой RTMP/OBS-ingest, свои RTSP-камеры, свой канал на
стриминговой платформе.

## Состав

| Файл | Назначение |
|---|---|
| `recorder.py` | демон, один процесс на источник, только stdlib |
| `config.json` | описание источников и квот |
| `stream-recorder@.service` | systemd-юнит (user-level, без sudo) |
| `recordings/<источник>/` | готовые файлы |

## Быстрый старт

Список источников:

```bash
python3 ~/stream/recorder.py --list
```

Разовый прогон на 60 секунд (для проверки):

```bash
python3 ~/stream/recorder.py --source selftest --duration 60
```

Постоянная работа через systemd (user-unit, sudo не нужен):

```bash
mkdir -p ~/.config/systemd/user && cp ~/stream/stream-recorder@.service ~/.config/systemd/user/ && systemctl --user daemon-reload
```

```bash
systemctl --user enable --now stream-recorder@my-obs
```

Чтобы юнит жил после выхода из SSH-сессии, включи lingering:

```bash
sudo loginctl enable-linger $USER
```

Логи:

```bash
journalctl --user -u stream-recorder@my-obs -f
```

## Настройка источника

```jsonc
"my-obs": {
  "label": "My OBS / RTMP ingest",
  "enabled": true,
  "mode": "direct",              // direct | streamlink
  "url": "rtmp://127.0.0.1:1935/live/mykey",
  "container": "ts",             // ts надёжнее всего для -c copy
  "remux_to_mp4": true,          // готовые сегменты автоматически → mp4 (+faststart)
  "segment_seconds": 900,        // длительность одного файла
  "poll_seconds": 20,            // как часто проверять, есть ли эфир
  "max_backoff_seconds": 300,    // потолок паузы после серии ошибок
  "retention": {
    "max_days": 14,              // удалять файлы старше N суток
    "max_gb": 2,                 // потолок объёма папки источника
    "min_free_gb": 3             // жёсткий страж свободного места на разделе
  }
}
```

Дополнительно: `rtsp_transport` (`tcp`/`udp`), `user_agent`, `headers`,
`filename_pattern` (strftime, по умолчанию `%Y-%m-%d_%H-%M-%S`), `out_dir`.

### Режим `streamlink`

Нужен для площадок, где поток не отдаётся прямой ссылкой (свой канал на Twitch и
т.п.). Пакет не входит в комплект, ставится отдельно:

```bash
sudo apt install -y streamlink
```

Демон вызовет `streamlink --stream-url <url> best`, получит медиа-URL и отдаст
его в `ffmpeg`.

## Защита диска

Три независимых ограничителя, проверяются перед стартом записи и далее раз в 30 с:

1. `max_days` — возраст файлов;
2. `max_gb` — объём папки источника;
3. `min_free_gb` — свободное место на разделе; при его нехватке демон удаляет
   самые старые файлы, а если этого мало — останавливает текущую запись и не
   начинает новую, пока место не освободится.

Файл, в который идёт запись прямо сейчас, под удаление не попадает никогда
(защита по mtime).

На этой машине сейчас свободно около 6 ГБ, поэтому дефолт консервативный:
`max_gb: 2`, `min_free_gb: 3`. Под реальную нагрузку значения нужно поднять
вместе с диском.

## Telegram-уведомления

В `config.json`:

```jsonc
"notify": { "telegram": { "enabled": true, "bot_token": "…", "chat_id": "…" } }
```

Сообщения приходят на старт записи, её завершение (с длительностью) и на
нехватку места. Сбой отправки уведомления никогда не ломает запись.

## Постоянный браузер без рабочего стола

Для публичных страниц, которые требуют однократной ручной проверки Cloudflare,
предусмотрен Chromium в виртуальном дисплее Xvfb. Сервис хранит профиль в
`browser-profile/`, автоматически перезапускает браузер и публикует VNC только
на `127.0.0.1:5901`.

```bash
mkdir -p ~/.config/systemd/user
cp ~/stream/browser-session.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now browser-session.service
```

Подключение с локального компьютера через SSH-туннель:

```bash
ssh -N -L 5901:127.0.0.1:5901 USER@VPS
```

После этого VNC-клиент подключается к `127.0.0.1:5901`. Порт не доступен
из интернета напрямую.

`browser-recorder.service` подключается к этой браузерной сессии, обновляет
страницу раз в минуту и ждёт публичный эфир. При появлении HLS он выбирает
вариант с максимальным bitrate и пишет H.264/AAC без перекодирования в
`recordings/katherine-ross/*.ts`. Приватные и платные показы игнорируются.

```bash
cp ~/stream/browser-recorder.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now browser-recorder.service
```

По умолчанию локальные TS ограничены 5 ГБ, а на разделе сохраняется минимум 5 ГБ
свободного места. Значения меняются через переменные `MAX_GB` и `MIN_FREE_GB`
в systemd override.

## Выгрузка завершённых записей на Яндекс Диск

Для тарифа Яндекс 360 используется WebDAV через `rclone`. Завершённый TS
перепаковывается в MP4 без перекодирования, загружается во временное имя,
проверяется по размеру, переименовывается и только затем удаляется с VPS.
Активный сегмент uploader не трогает.

Создай отдельный пароль приложения Яндекс для WebDAV, затем выполни в SSH:

```bash
cd ~/stream
./configure_yadisk.sh
```

Пароль вводится скрыто и сохраняется в исключённом из Git файле `yadisk.env`
с правами `600`. Состояние:

```bash
systemctl --user status yadisk-uploader.service
journalctl --user -u yadisk-uploader.service -f
cat ~/stream/runtime/yadisk-uploader.json
```

Для крупных файлов предпочтителен официальный REST API: WebDAV на некоторых
сетях может зависать после PUT. Создай приложение с доступом к Яндекс Диску,
получи OAuth-токен и введи его скрыто:

```bash
cd ~/stream
./configure_yadisk_oauth.sh
```

Если `YANDEX_DISK_OAUTH_TOKEN` присутствует, uploader автоматически использует
REST API; WebDAV остаётся резервным вариантом.

## Самовосстановление после reboot и зависаний

`stream-healthcheck.timer` запускается через две минуты после boot и далее раз
в минуту. Он проверяет heartbeat рекордера, доступность target-вкладки через
CDP и heartbeat uploader. Если процесс формально жив, но работа остановилась,
timer перезапускает браузерный конвейер. Здоровый работающий `ffmpeg` при этом
не прерывается. Chromium дополнительно профилактически перезапускается каждые
6 часов, но только вне записи. Для сервисов заданы ограничения памяти systemd.

```bash
systemctl --user status stream-healthcheck.timer
cat ~/stream/runtime/stream-healthcheck.json
cat ~/stream/runtime/browser-recorder-heartbeat.json
```

## Как это работает

```
poll ──► resolve_url ──► ffprobe (эфир есть?)
                              │нет──► пауза poll_seconds
                              │да
                              ▼
                   ffmpeg -c copy -f segment ──► recordings/<src>/*.ts
                              │
              обрыв ──► backoff 2^n (до max_backoff_seconds)

каждые 30 с: retention  +  remux .ts → .mp4  +  страж свободного места
```

Перекодирования нет нигде, кроме ремукса контейнера (`-c copy`), так что 2 vCPU
этой VPS хватает с большим запасом — нагрузка упирается в диск и сеть.

## Настройки VPS s262852

Шаблоны дополнительных настроек user-systemd находятся в `deploy/`: `browser-session-override.conf`, `browser-recorder-override.conf` и `stream-novnc.service`. Они используют локальный HTTP-прокси Xray `127.0.0.1:17890`, отдельный дисплей `:98` и страницу `https://ros.bonga-cams.com/katherine-ross`. Путь к Chromium и адрес прокси следует проверить перед переносом на другой сервер. noVNC слушает только `127.0.0.1:6081`; доступ с компьютера через `ssh -N -L 16082:127.0.0.1:6081 USER@VPS`, затем `http://127.0.0.1:16082/vnc.html?autoconnect=true`.

Для автозапуска включены `browser-session.service`, `browser-recorder.service`, `stream-novnc.service` и `yadisk-uploader.service`, а также `loginctl enable-linger USER`. Настройки и учётные данные Яндекс Диска в `yadisk.env` в Git не включаются. Скрипт `configure_yadisk.sh` проверяет авторизацию до сохранения новых настроек; успешная проверка не гарантирует завершение последующей загрузки.

### Выгрузка через API Яндекс Диска на VPS

На сервере используется rclone backend `yandex` с именем `streamapi` вместо WebDAV: при работе с крупными файлами WebDAV не возвращал ответ. Авторизация хранится в `~/.config/rclone/stream-yandex.conf` (права `600`), эта конфигурация содержит токены и не должна попадать в Git. В `~/stream/yadisk.env` задано `YADISK_REMOTE=streamapi`. Файлы `deploy/yadisk-uploader-api.conf` и `deploy/yadisk-uploader-direct.conf` устанавливаются в `~/.config/systemd/user/yadisk-uploader.service.d/`; они указывают путь к конфигурации rclone и обеспечивают прямое соединение с Яндексом. После установки выполните `systemctl --user daemon-reload` и `systemctl --user restart yadisk-uploader`. Для восстановления на новом сервере нужно отдельно авторизовать rclone backend `yandex` и создать файлы настроек; секреты не входят в репозиторий.

Готовый TS после проверки перепаковывается без перекодирования в локальный `.mp4.ready`; исходный TS удаляется. После загрузки MP4 во временное имя, проверки размера на Диске и переименования готового файла локальный `.mp4.ready` удаляется. При неудаче загрузки локальный MP4 сохраняется для повторной попытки. Проверка размера не является побайтовой проверкой содержимого.
