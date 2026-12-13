# max-telegram-bridge
Асинхронный read-only мост для пересылки сообщений, альбомов и файлов из групп MAX, WhatsApp и VK в отдельные темы (топики) Telegram.

# MAX & WhatsApp & VK -> Telegram Topics Bridge

Асинхронные userbot-мосты на Python для односторонней пересылки сообщений в реальном времени из групповых чатов **MAX**, **WhatsApp** и **VK** в отдельные темы (топики) частной супергруппы **Telegram**.

> **Важно о статусе проектов:**
> * **Основной модуль — мост для MAX (`main.py`).** Он детально проработан, протестирован в реальных чатах и поддерживает большую часть специфичных форматов мессенджера MAX (включая системные уведомления, опросы, пересылки и альбомы).
> * **Дополнительный модуль — мост для WhatsApp (`wa_bridge.py`).** Добавлен как вспомогательное расширение под ту же архитектуру. Он выполняет базовую пересылку текста и медиа, но шлифовался значительно меньше и требует более аккуратного обращения с аккаунтом (подробнее в разделе про WhatsApp ниже).
> * **Дополнительный модуль — мост для VK (`vk_bridge.py`).** Новое экспериментальное расширение под ту же архитектуру. Он ещё не достаточно протестирован, но теоретический риск для вашего аккаунта мал (подробнее в разделе про VK ниже).

---

## Основные возможности

* **Режим строгого чтения (Read-Only / «полный молчун»):** скрипты работают исключительно на приём событий. Аккаунты в MAX, WhatsApp и VK **никогда** не отправляют сообщения в группы, не ставят реакции и не отправляют отметки о прочтении.
* **Мульти-маршрутизация (до 20 групп на каждый мессенджер):** каждый групповой чат привязывается к своей теме (`message_thread_id`) в одной супергруппе Telegram.
* **Поддержка контента и медиа:**
  * Текст с жирным заголовком имени отправителя и встроенным предпросмотром ссылок.
  * Группировка нескольких фото, видео и документов в единые альбомы Telegram (`sendMediaGroup`).
  * Пересылка голосовых сообщений.
  * Пометка пересланных сообщений (*«пересланное сообщение»*).
  * Форматирование опросов с вопросом и списком вариантов ответа.
  * Текстовые заглушки для стикеров (`[Стикер]`) и контактов (с автоматическим скрытием номера телефона).
  * **Обход лимита Telegram Bot API (50 МБ):** файлы тяжелее 48 МБ не скачиваются и не ломают очередь — скрипт пересылает текст сообщения с пометкой о превышении размера.
* **Универсальная поддержка прокси:** поддержка `HTTP`, `HTTPS` и `SOCKS5`.
* **Проверка аптайма (`пинг`):** на сообщение `пинг` (в любом регистре) в специально выделенной теме Telegram бот отвечает `В сети`.
* **Автоперезапуск:** готовые `.bat`-скрипты для Windows перезапускают упавший мост через 5 секунд при обрывах сети.

---

## Структура репозитория

```text
├── main.py              # Основной мост: MAX -> Telegram + обработчик команды "пинг"
├── wa_bridge.py         # Дополнительный мост: WhatsApp -> Telegram
├── vk_bridge.py         # Дополнительный мост: VK -> Telegram
├── install.bat          # Установка окружения, зависимостей и создание .env в один клик (Windows)
├── run_max.bat          # Запуск моста MAX с бесконечным циклом автоперезапуска
├── run_wa.bat           # Запуск моста WhatsApp с бесконечным циклом автоперезапуска
├── run_vk.bat           # Запуск моста VK с бесконечным циклом автоперезапуска
├── start_all.bat        # Одновременный запуск мостов в отдельных окнах
├── requirements.txt     # Список Python-зависимостей
├── .env.example         # Шаблон файла конфигурации
└── .gitignore           # Исключение секретов (.env) и файлов сессий (cache/) из Git
```

---

## Быстрый старт на Windows

### Шаг 1. Установка Python
Убедитесь, что установлен **Python 3.10 или новее**. При установке на Windows обязательно поставьте галочку **«Add Python to PATH»**.

### Шаг 2. Автоматическая установка зависимостей
1. Скачайте репозиторий (кнопка **Code -> Download ZIP** и распакуйте в удобную папку, либо через `git clone`).
2. Запустите файл **`install.bat`**.
3. Скрипт сам создаст виртуальное окружение `venv`, установит все библиотеки из `requirements.txt` и создаст рабочий файл `.env` из шаблона `.env.example`.

---

## Настройка Telegram и файла `.env`

Откройте созданный файл **`.env`** в любом текстовом редакторе (Блокнот, VS Code) и заполните параметры:

### 1. Подготовка бота и группы в Telegram
1. Создайте бота у **@BotFather** (`/newbot`) и впишите полученный токен в `TG_BOT_TOKEN`.
2. Создайте частную супергруппу в Telegram и включите в её настройках **Темы (Topics)**.
3. Добавьте бота в эту группу и **назначьте его администратором** (это обязательно, чтобы бот мог писать в темы и видеть сообщения `пинг` без слэша).
4. Узнайте `TG_GROUP_ID` и ID нужных тем:
   * Скопируйте ссылку на любое сообщение внутри нужной темы (ПКМ по сообщению -> *Копировать ссылку*).
   * Ссылка имеет вид `https://t.me/c/2198765432/15/48`, где:
     * `2198765432` — ID группы (для `.env` добавьте префикс `-100`, получится `TG_GROUP_ID=-1002198765432`);
     * `15` — ID этой темы (`TG_TOPIC_1_ID=15`). Для основной темы *General* ID всегда равен `1`.

### 2. Настройка прокси (`TG_PROXY_URL` и `WA_PROXY_URL`)
Если на сервере заблокирован доступ к Telegram или WhatsApp, укажите адрес локального или сетевого прокси:
* **Для стандартных VPN-клиентов на ПК** (Happ, v2rayN, Nekoray, Clash — обычно поднимают локальный HTTP-порт):
  ```env
  TG_PROXY_URL=http://127.0.0.1:10809
  ```
* **Для прокси на роутере или VPN-клиентов с поддержкой SOCKS**:
  ```env
  TG_PROXY_URL=socks5://192.168.1.1:10808
  ```
* По умолчанию сам **MAX** работает напрямую без прокси (чтобы не вызывать срабатываний антифрода), а **WhatsApp** наследует `TG_PROXY_URL`. Если для WhatsApp нужно прямое подключение без прокси, укажите `WA_PROXY_URL=direct`.

---

## Первый запуск и привязка аккаунтов

### 1. Запуск моста MAX (`run_max.bat`)
1. Впишите в `.env` свой номер телефона (`MAX_PHONE=+79000000000`) и сохраните файл.
2. Запустите **`run_max.bat`**.
3. При первом запуске библиотека запросит в консоли код подтверждения из SMS — введите его и нажмите `Enter`. Сессия сохранится в `cache/main.db`, при перезапусках код больше не потребуется.
4. Сразу после входа скрипт выведет в консоль список всех ваших чатов и групп в MAX с их числовыми `ID`.
5. Скопируйте нужные `ID` в `.env` (`MAX_GROUP_1_ID=...` и `TG_TOPIC_1_ID=...`), сохраните файл и перезапустите `run_max.bat`.

### 2. Запуск моста WhatsApp (`run_wa.bat`) — опционально
1. Запустите **`run_wa.bat`**.
2. В окне консоли появится QR-код (если он не помещается целиком, уменьшите масштаб шрифта консоли).
3. Откройте WhatsApp на телефоне -> **Настройки -> Связанные устройства -> Привязка устройства** и отсканируйте QR-код. Сессия сохранится в `cache/wa_session.sqlite3`.
4. После подключения в консоли появится список групп с их `JID` (вида `120363012345678901@g.us`). Впишите их в `.env` (`WA_GROUP_1_JID=...` и `TG_WA_TOPIC_1_ID=...`) и перезапустите `run_wa.bat`.

### 3. Запуск моста VK (`run_vk.bat`) — опционально
1. Получите бессрочный `offline`-токен пользователя VK с правами `messages,offline` и впишите его в `.env` в поле `VK_TOKEN=vk1.a....`. Рекомендуемый сервис для получения токена: https://vkhost.github.io/, id приложения 7793118 (Звонки ВКонтакте)
2. Запустите **`run_vk.bat`** (подключение к VK всегда идёт напрямую с домашнего IP без прокси для безопасности аккаунта).
3. Сразу после входа скрипт выведет в консоль список доступных групповых бесед с их `peer_id` (вида `2000000042`).
4. Впишите нужные ID в `.env` (`VK_CHAT_1_ID=...` и `TG_VK_TOPIC_1_ID=...`), сохраните файл и перезапустите `run_vk.bat`.

### 3. Штатная работа
После первичной настройки используйте **`start_all.bat`** — он запустит мосты в отдельных подписанных окнах. Если вам нужен только MAX, используйте только `run_max.bat`.

---

## Запуск на Linux / macOS (вручную)

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Заполните .env и запустите нужный скрипт:
python main.py
# или в отдельном окне / screen / systemd:
python wa_bridge.py
```

---

## Автозапуск 24/7 на Windows

* **Через папку автозагрузки (если настроен автовход в Windows):** нажмите `Win + R` -> введите `shell:startup` -> поместите туда ярлык на `start_all.bat` (или `run_max.bat`).
* **В фоне до входа пользователя (через Планировщик задач):** откройте `taskschd.msc` -> *Создать задачу* -> отметьте *«Выполнять для всех пользователей»* -> триггер *«При запуске»* (с задержкой 30 секунд на инициализацию сети) -> действие: запуск `run_max.bat` (и при необходимости второй/третьей задачей `run_wa.bat`/`run_vk.bat`).

---

## Важные примечания и безопасность

1. **Конфиденциальность сессий:** никогда не передавайте третьим лицам файл `.env` и папку `cache/` (`main.db`, `wa_session.sqlite3`) — в них хранятся токены доступа к вашим аккаунтам.
2. **Особенности WhatsApp (`wa_bridge.py`):**
   * Не рекомендуется использовать основной личный номер WhatsApp — лучше завести отдельный аккаунт на запасную SIM-карту и дать ему отлежаться 2–3 дня перед привязкой.
   * По правилам WhatsApp Multi-Device привязанные устройства автоматически отключаются, если основной клиент на телефоне не выходил в сеть дольше **14 дней**. Раз в 1–2 недели открывайте WhatsApp на телефоне для продления сессии.
3. **Ответственность за аккаунты:** скрипты работают по принципу юзербота (через неофициальные API и эмуляцию клиента), что формально нарушает пользовательские соглашения MAX, WhatsApp и VK. Несмотря на строгий режим «только чтение», риск заморозки или блокировки учётной записи антифрод-системами всегда остаётся. Вы используете проект на свой страх и риск — автор не несёт ответственности за возможные ограничения ваших аккаунтов (по возможности используйте отдельные запасные номера).

---

## Планы на будущее
1. Добавить поддержку нескольких супер групп
2. Добавить поддержку пересылки TG -> TG
3. Объединить разные скрипты в один удобный bat файл, с возможностью включения/выключения отдельных мостов
4. Добавить единый bat файл для удобной настройки без редактирования конфига
5. Добавить полноценную поддержку linux (и возможно позже сделать упор на неё), и готовые docer контейнеры для быстрого старта
6. Обновить README с скриншотами работы скриптов

---

# max-telegram-bridge (English)
An asynchronous, read-only bridge for forwarding messages, media albums, and files from MAX, WhatsApp, and VK group chats into dedicated Telegram Topics.

# MAX, WhatsApp & VK -> Telegram Topics Bridge

Asynchronous Python userbot bridges for real-time, one-way message forwarding from **MAX**, **WhatsApp**, and **VK** group chats into separate Topics within a private **Telegram** supergroup.

> **Important Project Status Note:**
> * **Core Module — MAX Bridge (`main.py`):** Thoroughly developed, battle-tested in live chats, and supports most MAX-specific formats (including system notifications, polls, forwarded messages, and media albums).
> * **Additional Module — WhatsApp Bridge (`wa_bridge.py`):** Added as a secondary extension sharing the same architecture. It handles basic text and media forwarding, though it has undergone significantly less polishing and requires more careful account handling (see the WhatsApp section below for details).
> * **Additional Module — VK Bridge (`vk_bridge.py`):** A new experimental extension built on the same architecture. It has not yet been extensively tested, though the theoretical risk to your account is low (see the VK section below for details).

---

## Key Features

* **Strict Read-Only Mode ("Silent Mode"):** The scripts operate strictly as passive event listeners. Your MAX, WhatsApp, and VK accounts **never** send messages to groups, leave reactions, or trigger read receipts.
* **Multi-Chat Routing (up to 20 groups per messenger):** Each source group chat maps directly to its own dedicated Topic (`message_thread_id`) inside a single Telegram supergroup.
* **Rich Content & Media Support:**
  * Text messages formatted with the sender's name in bold and inline link previews.
  * Grouping of multiple photos, videos, and documents into unified Telegram media albums (`sendMediaGroup`).
  * Voice message forwarding.
  * Labels for forwarded messages (*"forwarded message"*).
  * Clean formatting for polls, displaying the question and list of options.
  * Text placeholders for stickers (`[Sticker]` / `[Стикер]`) and shared contacts (with automatic phone number masking).
  * **Telegram Bot API 50 MB Limit Bypass:** Files larger than 48 MB are skipped during download so they don't stall the queue—instead, the script forwards the message text along with a file-size warning.
* **Universal Proxy Support:** Supports `HTTP`, `HTTPS`, and `SOCKS5` proxies.
* **Uptime Health Check (`пинг`):** Sending `пинг` (Russian for "ping", case-insensitive) in a designated Telegram Topic prompts the bot to reply with `В сети` ("Online").
* **Auto-Restart:** Ready-to-use Windows `.bat` scripts automatically restart a crashed bridge after 5 seconds if the network drops.

---

## Repository Structure

```text
├── main.py              # Core bridge: MAX -> Telegram + "пинг" health-check handler
├── wa_bridge.py         # Additional bridge: WhatsApp -> Telegram
├── vk_bridge.py         # Additional bridge: VK -> Telegram
├── install.bat          # One-click setup for virtual environment, dependencies, and .env (Windows)
├── run_max.bat          # Launches the MAX bridge in an infinite auto-restart loop
├── run_wa.bat           # Launches the WhatsApp bridge in an infinite auto-restart loop
├── run_vk.bat           # Launches the VK bridge in an infinite auto-restart loop
├── start_all.bat        # Launches all bridges simultaneously in separate terminal windows
├── requirements.txt     # Python dependencies list
├── .env.example         # Configuration template file
└── .gitignore           # Excludes secrets (.env) and session files (cache/) from Git
```

---

## Quick Start on Windows

### Step 1. Install Python
Make sure you have **Python 3.10 or newer** installed. During installation on Windows, be sure to check **"Add Python to PATH"**.

### Step 2. Automatic Dependency Installation
1. Download the repository (click **Code -> Download ZIP** and extract it to a convenient folder, or clone it via `git clone`).
2. Run **`install.bat`**.
3. The script will automatically create a `venv` virtual environment, install all required packages from `requirements.txt`, and generate a working `.env` file from `.env.example`.

---

## Configuring Telegram & `.env`

Open the generated **`.env`** file in any text editor (Notepad, VS Code) and fill in your parameters:

### 1. Setting Up the Telegram Bot & Supergroup
1. Create a bot via **@BotFather** (`/newbot`) and paste the generated token into `TG_BOT_TOKEN`.
2. Create a private Telegram supergroup and enable **Topics** in the group settings.
3. Add your bot to this supergroup and **promote it to Administrator** (this is required so the bot can post into Topics and read plain-text `пинг` commands without a slash).
4. Retrieve your `TG_GROUP_ID` and target Topic IDs:
   * Copy the link to any message inside the target Topic (right-click the message -> *Copy Message Link*).
   * The link will look like `https://t.me/c/2198765432/15/48`, where:
     * `2198765432` is the group ID (prepend `-100` for `.env`, making it `TG_GROUP_ID=-1002198765432`);
     * `15` is the Topic ID (`TG_TOPIC_1_ID=15`). For the default *General* topic, the ID is always `1`.

### 2. Proxy Configuration (`TG_PROXY_URL` & `WA_PROXY_URL`)
If access to Telegram or WhatsApp is restricted on your network/server, specify a local or network proxy URL:
* **For standard desktop VPN clients** (Happ, v2rayN, Nekoray, Clash — typically expose a local HTTP port):
  ```env
  TG_PROXY_URL=http://127.0.0.1:10809
  ```
* **For router-level proxies or SOCKS-enabled VPN clients**:
  ```env
  TG_PROXY_URL=socks5://192.168.1.1:10808
  ```
* By default, **MAX** connects directly without a proxy (to avoid triggering anti-fraud systems), while **WhatsApp** inherits `TG_PROXY_URL`. If you want WhatsApp to connect directly without a proxy, set `WA_PROXY_URL=direct`.

---

## First Run & Account Linking

### 1. Starting the MAX Bridge (`run_max.bat`)
1. Enter your phone number in `.env` (`MAX_PHONE=+79000000000`) and save the file.
2. Run **`run_max.bat`**.
3. On first launch, the library will prompt you in the console for an SMS verification code—enter it and press `Enter`. Your session will be saved in `cache/main.db`, so you won't need to re-enter the code on subsequent restarts.
4. Immediately after logging in, the script will print a list of all your MAX chats and groups along with their numeric `ID`s.
5. Copy the desired `ID`s into `.env` (`MAX_GROUP_1_ID=...` and `TG_TOPIC_1_ID=...`), save the file, and restart `run_max.bat`.

### 2. Starting the WhatsApp Bridge (`run_wa.bat`) — Optional
1. Run **`run_wa.bat`**.
2. A QR code will appear in the console window (if it doesn't fit completely on screen, reduce the console font size).
3. Open WhatsApp on your phone -> **Settings -> Linked Devices -> Link a Device** and scan the QR code. Your session will be saved to `cache/wa_session.sqlite3`.
4. Once connected, the console will display a list of your groups along with their `JID`s (formatted like `120363012345678901@g.us`). Add them to `.env` (`WA_GROUP_1_JID=...` and `TG_WA_TOPIC_1_ID=...`) and restart `run_wa.bat`.

### 3. Starting the VK Bridge (`run_vk.bat`) — Optional
1. Obtain a permanent `offline` VK user token with `messages,offline` permissions and paste it into `.env` under `VK_TOKEN=vk1.a....`. Recommended service for generating the token: https://vkhost.github.io/ (use App ID `7793118` — *VK Calls / Звонки ВКонтакте*).
2. Run **`run_vk.bat`** (connections to VK always go directly through your residential IP without a proxy to keep your account safe).
3. Right after logging in, the script will print a list of available group chats with their `peer_id`s (formatted like `2000000042`).
4. Add the desired IDs to `.env` (`VK_CHAT_1_ID=...` and `TG_VK_TOPIC_1_ID=...`), save the file, and restart `run_vk.bat`.

### 4. Normal Operation
Once initial setup is complete, use **`start_all.bat`** to launch all bridges in separate labeled terminal windows. If you only need MAX, just run `run_max.bat`.

---

## Running on Linux / macOS (Manual Setup)

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Fill out .env and run the desired script:
python main.py
# Or run additional bridges in a separate terminal / screen / systemd service:
python wa_bridge.py
```

---

## 24/7 Autostart on Windows

* **Via the Startup Folder (if Windows auto-login is enabled):** Press `Win + R` -> type `shell:startup` -> place a shortcut to `start_all.bat` (or `run_max.bat`) inside the folder.
* **In the Background Before User Login (via Task Scheduler):** Open `taskschd.msc` -> *Create Task* -> select *"Run whether user is logged on or not"* -> set the trigger to *"At startup"* (with a 30-second delay to let the network initialize) -> set the action to start `run_max.bat` (and optionally create second/third tasks for `run_wa.bat` and `run_vk.bat`).

---

## Important Notes & Security

1. **Session Privacy:** Never share your `.env` file or the `cache/` directory (`main.db`, `wa_session.sqlite3`) with third parties—they contain active authentication tokens for your accounts.
2. **WhatsApp Specifics (`wa_bridge.py`):**
   * Using your primary personal WhatsApp number is not recommended. Ideally, register a dedicated account on a secondary SIM card and let it warm up for 2–3 days before linking.
   * Under WhatsApp Multi-Device rules, linked devices are automatically logged out if the primary mobile client stays offline for more than **14 days**. Open WhatsApp on your phone once every 1–2 weeks to keep the session alive.
3. **Account Disclaimer:** These scripts operate as userbots (using unofficial APIs and client emulation), which technically violates the Terms of Service of MAX, WhatsApp, and VK. Despite the strict read-only behavior, there is always a risk of account suspension or bans by anti-fraud systems. Use this project at your own risk—the author assumes no responsibility for any restrictions placed on your accounts (use dedicated burner/secondary numbers whenever possible).

---

## Roadmap

1. Add support for multiple Telegram supergroups.
2. Add support for `Telegram -> Telegram` forwarding.
3. Consolidate separate launch scripts into a single `.bat` launcher with toggles to enable/disable individual bridges.
4. Add a unified interactive `.bat` setup wizard so users don't have to manually edit config files.
5. Add full Linux support (and potentially shift primary focus to Linux), along with ready-to-use Docker containers for quick deployment.
6. Update the README with screenshots of the bridges in action.
