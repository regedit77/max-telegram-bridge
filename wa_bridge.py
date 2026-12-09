import asyncio
import html
import logging
import os
import re
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


def normalize_proxy_url(raw_url: str) -> str:
    """Нормализует адрес прокси (поддерживает http://, https://, socks4://, socks5://)."""
    url = raw_url.strip()
    if not url or url.lower() in ("direct", "none", "off"):
        return ""
    if "://" not in url:
        url = f"http://{url}"
    return url


# Загружаем .env и задаём прокси ДО импорта neonize,
# чтобы Go-движок whatsmeow подхватил HTTP/HTTPS/SOCKS5 прокси при инициализации
load_dotenv()
_raw_wa_proxy = os.getenv("WA_PROXY_URL", "").strip()
if _raw_wa_proxy.lower() in ("direct", "none", "off"):
    WA_PROXY_URL = ""
else:
    WA_PROXY_URL = normalize_proxy_url(_raw_wa_proxy or os.getenv("TG_PROXY_URL", ""))

if WA_PROXY_URL:
    os.environ["HTTPS_PROXY"] = WA_PROXY_URL
    os.environ["HTTP_PROXY"] = WA_PROXY_URL
    os.environ["ALL_PROXY"] = WA_PROXY_URL

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramEntityTooLarge
from aiogram.types import (
    FSInputFile,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
)
from neonize.aioze.client import NewAClient
from neonize.aioze.events import ConnectedEv, MessageEv

try:
    from neonize.aioze.events import UndecryptableMessageEv
except ImportError:
    UndecryptableMessageEv = None  # type: ignore

from neonize.utils.jid import Jid2String

# ---------------------------------------------------------------------------
# Логирование
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("wa_to_tg_bridge")

# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_GROUP_ID_RAW = os.getenv("TG_GROUP_ID", "").strip()
TG_PROXY_URL = normalize_proxy_url(os.getenv("TG_PROXY_URL", ""))

if not TG_BOT_TOKEN or not TG_GROUP_ID_RAW:
    raise RuntimeError("Не заполнены TG_BOT_TOKEN или TG_GROUP_ID в .env")

TG_GROUP_ID = int(TG_GROUP_ID_RAW)

MAX_FILE_SIZE_BYTES = 48 * 1024 * 1024
OVERSIZE_STUB = "[Вложение не переслано: размер файла превышает лимит 50 МБ]"
TG_CAPTION_LIMIT = 1000
TG_MESSAGE_LIMIT = 4000
URL_REGEX = re.compile(r"https?://[^\s<>\"']+")


def load_wa_routes() -> dict[str, int]:
    """Собирает словарь маршрутизации {wa_group_jid_lower: tg_topic_id} из .env (до 20 групп)."""
    routes: dict[str, int] = {}

    # Обратная совместимость с одиночными переменными WA_GROUP_JID / TG_WA_TOPIC_ID
    single_jid = os.getenv("WA_GROUP_JID", "").strip().lower()
    single_topic = os.getenv("TG_WA_TOPIC_ID", "").strip()
    if single_jid and single_topic:
        routes[single_jid] = int(single_topic)

    # Нумерованные маршруты WA_GROUP_1_JID .. WA_GROUP_20_JID
    for idx in range(1, 21):
        jid_str = os.getenv(f"WA_GROUP_{idx}_JID", "").strip().lower()
        topic_str = os.getenv(f"TG_WA_TOPIC_{idx}_ID", "").strip()
        if jid_str and topic_str:
            routes[jid_str] = int(topic_str)

    return routes


WA_ROUTES = load_wa_routes()

# ---------------------------------------------------------------------------
# Инициализация клиентов (WhatsApp — строго только чтение)
# ---------------------------------------------------------------------------
Path("cache").mkdir(exist_ok=True)
wa_client = NewAClient("cache/wa_session.sqlite3")

tg_session = AiohttpSession(proxy=TG_PROXY_URL) if TG_PROXY_URL else None
tg_bot = Bot(
    token=TG_BOT_TOKEN,
    session=tg_session,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)

PROCESSED_IDS: OrderedDict[str, bool] = OrderedDict()
MAX_PROCESSED_CACHE = 2000

ALBUM_WAIT_SECONDS = 1.5
# {buffer_key: [(media_bytes, filename, media_kind, base_body, has_caption_text, raw_text, sender_name), ...]}
WA_ALBUM_BUFFERS: dict[str, list[tuple[bytes, str, str, str, bool, str, str]]] = {}
WA_ALBUM_TASKS: dict[str, asyncio.Task[Any]] = {}


def is_duplicate_id(msg_id: str) -> bool:
    return bool(msg_id and msg_id in PROCESSED_IDS)


def mark_id_processed(msg_id: str) -> None:
    if not msg_id:
        return
    PROCESSED_IDS[msg_id] = True
    if len(PROCESSED_IDS) > MAX_PROCESSED_CACHE:
        PROCESSED_IDS.popitem(last=False)


def has_field(proto_obj: Any, field_name: str) -> bool:
    """Безопасно проверяет наличие поля в protobuf-сообщении WhatsApp."""
    if proto_obj is None:
        return False
    try:
        return bool(proto_obj.HasField(field_name))
    except ValueError:
        val = getattr(proto_obj, field_name, None)
        return bool(val)


def unwrap_wa_message(msg: Any) -> Any:
    """
    Распаковывает обёртки WhatsApp (исчезающие сообщения в группах,
    документы с подписью, viewOnce и т.д.) до реального содержимого.
    """
    current = msg
    for _ in range(5):
        if current is None:
            break
        if has_field(current, "ephemeralMessage"):
            current = current.ephemeralMessage.message
        elif has_field(current, "viewOnceMessage"):
            current = current.viewOnceMessage.message
        elif has_field(current, "viewOnceMessageV2"):
            current = current.viewOnceMessageV2.message
        elif has_field(current, "viewOnceMessageV2Extension"):
            current = current.viewOnceMessageV2Extension.message
        elif has_field(current, "documentWithCaptionMessage"):
            current = current.documentWithCaptionMessage.message
        elif has_field(current, "editedMessage"):
            current = current.editedMessage.message
        elif has_field(current, "associatedChildMessage"):
            current = current.associatedChildMessage.message
        elif has_field(current, "botInvokeMessage"):
            current = current.botInvokeMessage.message
        else:
            break
    return current


def build_link_preview_options(raw_text: str) -> LinkPreviewOptions:
    """Включает предпросмотр только для первой ссылки в тексте."""
    urls = URL_REGEX.findall(raw_text)
    if not urls:
        return LinkPreviewOptions(is_disabled=True)
    return LinkPreviewOptions(is_disabled=False, url=urls[0])


def split_text_chunks(text: str, limit: int = TG_MESSAGE_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    return [text[i : i + limit] for i in range(0, len(text), limit)]


async def send_text_to_topic(
    topic_id: int,
    formatted_text: str,
    raw_text_for_preview: str = "",
) -> None:
    preview_opts = build_link_preview_options(raw_text_for_preview)
    chunks = split_text_chunks(formatted_text)
    for idx, chunk in enumerate(chunks):
        await tg_bot.send_message(
            chat_id=TG_GROUP_ID,
            message_thread_id=topic_id,
            text=chunk,
            link_preview_options=preview_opts if idx == 0 else LinkPreviewOptions(is_disabled=True),
        )


async def send_media_to_topic(
    topic_id: int,
    file_path: Path,
    media_kind: str,
    caption: str | None = None,
) -> None:
    input_file = FSInputFile(path=str(file_path), filename=file_path.name)

    if media_kind == "photo":
        await tg_bot.send_photo(
            chat_id=TG_GROUP_ID,
            message_thread_id=topic_id,
            photo=input_file,
            caption=caption,
        )
    elif media_kind == "video":
        await tg_bot.send_video(
            chat_id=TG_GROUP_ID,
            message_thread_id=topic_id,
            video=input_file,
            caption=caption,
        )
    elif media_kind == "voice":
        await tg_bot.send_voice(
            chat_id=TG_GROUP_ID,
            message_thread_id=topic_id,
            voice=input_file,
            caption=caption,
        )
    else:
        await tg_bot.send_document(
            chat_id=TG_GROUP_ID,
            message_thread_id=topic_id,
            document=input_file,
            caption=caption,
        )


async def send_media_group_to_topic(
    topic_id: int,
    items: list[tuple[Path, str]],
    caption: str | None = None,
) -> None:
    """Отправляет список (file_path, media_kind) как альбом(ы) по 2–10 файлов."""
    if not items:
        return

    chunks = [items[i : i + 10] for i in range(0, len(items), 10)]
    for chunk_idx, chunk in enumerate(chunks):
        chunk_caption = caption if chunk_idx == 0 else None

        if len(chunk) == 1:
            f_path, m_kind = chunk[0]
            await send_media_to_topic(
                topic_id=topic_id,
                file_path=f_path,
                media_kind=m_kind,
                caption=chunk_caption,
            )
            continue

        media_group = []
        for item_idx, (f_path, m_kind) in enumerate(chunk):
            input_file = FSInputFile(path=str(f_path), filename=f_path.name)
            item_caption = chunk_caption if item_idx == 0 else None

            if m_kind == "photo":
                media_group.append(InputMediaPhoto(media=input_file, caption=item_caption))
            elif m_kind == "video":
                media_group.append(InputMediaVideo(media=input_file, caption=item_caption))
            else:
                media_group.append(InputMediaDocument(media=input_file, caption=item_caption))

        await tg_bot.send_media_group(
            chat_id=TG_GROUP_ID,
            message_thread_id=topic_id,
            media=media_group,
        )


async def _flush_wa_album_after_delay(buffer_key: str, topic_id: int) -> None:
    """Ждёт 1.5 сек после последнего медиа от отправителя в чате и отправляет альбом."""
    await asyncio.sleep(ALBUM_WAIT_SECONDS)
    WA_ALBUM_TASKS.pop(buffer_key, None)
    entries = WA_ALBUM_BUFFERS.pop(buffer_key, [])
    if not entries:
        return

    chosen_entry = next((e for e in entries if e[4]), entries[0])
    base_body = chosen_entry[3]
    raw_text = chosen_entry[5]
    sender_name = chosen_entry[6]

    caption_used = False
    if len(base_body) > TG_CAPTION_LIMIT:
        try:
            await send_text_to_topic(topic_id, base_body, raw_text_for_preview=raw_text)
            caption_used = True
        except Exception as exc:
            logger.error("Ошибка отправки длинной подписи альбома из WA: %s", exc)

    with tempfile.TemporaryDirectory(prefix="wa_album_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        saved_items: list[tuple[Path, str]] = []

        for idx, (m_bytes, fname, m_kind, _, _, _, _) in enumerate(entries, start=1):
            safe_name = Path(fname).name
            local_file = tmp_path / f"{idx}_{safe_name}"
            local_file.write_bytes(m_bytes)
            saved_items.append((local_file, m_kind))

        visual_items = [item for item in saved_items if item[1] in ("photo", "video")]
        doc_items = [item for item in saved_items if item[1] == "document"]

        for group in (visual_items, doc_items):
            if not group:
                continue
            try:
                caption = base_body if not caption_used else None
                await send_media_group_to_topic(topic_id, group, caption=caption)
                caption_used = True
                logger.info(
                    "Переслано вложений (%d шт.) из WA в тему TG %s от %s",
                    len(group),
                    topic_id,
                    sender_name,
                )
            except (TelegramEntityTooLarge, TelegramBadRequest) as exc:
                if "too big" in str(exc).lower() or "entity too large" in str(exc).lower():
                    stub_html = f"<i>{html.escape(OVERSIZE_STUB)}</i>"
                    final_text = f"{base_body}\n\n{stub_html}" if not caption_used else stub_html
                    await send_text_to_topic(topic_id, final_text, raw_text_for_preview=raw_text)
                else:
                    logger.error("Ошибка Telegram API при отправке альбома из WA: %s", exc)
            except Exception as exc:
                logger.error("Сбой при отправке альбома из WA: %s", exc)


def format_wa_contact(contact_msg: Any) -> str:
    """Форматирует контакт WhatsApp со скрытым номером телефона."""
    display_name = (getattr(contact_msg, "displayName", "") or "").strip()
    if not display_name:
        vcard = getattr(contact_msg, "vcard", "") or ""
        for line in vcard.splitlines():
            if line.upper().startswith("FN:"):
                display_name = line.split(":", 1)[1].strip()
                break

    if display_name:
        return f"[Контакт: {display_name}, номер телефона скрыт]"
    return "[Контакт: номер телефона скрыт]"


def format_wa_poll(poll_msg: Any) -> str:
    """Форматирует опрос WhatsApp в HTML по заданному шаблону."""
    question = (getattr(poll_msg, "name", "") or "").strip()
    options: list[str] = []

    for opt in getattr(poll_msg, "options", []) or []:
        opt_name = (getattr(opt, "optionName", "") or "").strip()
        if opt_name:
            options.append(opt_name)

    lines = ["<i>[Опрос]</i>"]
    if question:
        lines.append(f"\n<i><u>{html.escape(question)}</u></i>")
    if options:
        opts_html = "\n".join(f"<i>- {html.escape(opt)}</i>" for opt in options)
        lines.append(f"\n{opts_html}")

    return "\n".join(lines)


def check_is_forwarded(sub_msg: Any) -> bool:
    """Проверяет флаг пересылки в contextInfo вложенного сообщения."""
    ctx = getattr(sub_msg, "contextInfo", None)
    if ctx is None:
        return False
    is_fwd = bool(getattr(ctx, "isForwarded", False))
    fwd_score = int(getattr(ctx, "forwardingScore", 0) or 0)
    return is_fwd or fwd_score > 0


# ---------------------------------------------------------------------------
# Обработчики событий WhatsApp (СТРОГО ТОЛЬКО ЧТЕНИЕ!)
# ---------------------------------------------------------------------------
@wa_client.event(ConnectedEv)
async def on_wa_connected(client: NewAClient, event: ConnectedEv) -> None:
    logger.info("Успешное подключение к WhatsApp!")
    logger.info("Прокси WhatsApp: %s", WA_PROXY_URL or "отключен (напрямую)")
    logger.info("Прокси Telegram: %s", TG_PROXY_URL or "отключен (напрямую)")
    logger.info("Активных маршрутов (WA -> TG Topic): %d", len(WA_ROUTES))
    for w_jid, t_id in WA_ROUTES.items():
        logger.info("  Маршрут: WA %s -> TG topic_id=%s", w_jid, t_id)

    if not WA_ROUTES:
        logger.warning(
            "ВНИМАНИЕ: Заполните WA_GROUP_1_JID и TG_WA_TOPIC_1_ID в .env после выбора группы ниже!"
        )

    try:
        groups = await client.get_joined_groups()
        logger.info("=== Список доступных групп в WhatsApp ===")
        for group in groups or []:
            jid_str = Jid2String(group.JID)
            group_name = getattr(getattr(group, "GroupName", None), "Name", "") or "(без названия)"
            logger.info("  JID: %s | Название: %s", jid_str, group_name)
        logger.info("=========================================")
    except Exception as exc:
        logger.error("Ошибка при получении списка групп WhatsApp: %s", exc)


if UndecryptableMessageEv is not None:

    @wa_client.event(UndecryptableMessageEv)
    async def on_wa_undecryptable(client: NewAClient, event: Any) -> None:
        logger.warning(
            "Нерасшифрованное сообщение WA (идёт синхронизация ключей группы): %s",
            event,
        )


@wa_client.event(MessageEv)
async def on_wa_message(client: NewAClient, event: MessageEv) -> None:
    info = event.Info
    source = info.MessageSource
    chat_jid = Jid2String(source.Chat).strip().lower()

    # 1. Фильтрация: слушаем ТОЛЬКО заданные в .env группы WhatsApp
    topic_id = WA_ROUTES.get(chat_jid)
    if topic_id is None:
        return

    # 2. Игнорируем собственные исходящие сообщения
    if getattr(source, "IsFromMe", False):
        return

    # 3. Защита от дублей
    msg_id = getattr(info, "ID", "")
    if is_duplicate_id(msg_id):
        return

    sender_jid = Jid2String(source.Sender)
    sender_phone_fallback = sender_jid.split("@")[0] if sender_jid else "Неизвестный"
    sender_name = (getattr(info, "Pushname", "") or "").strip() or sender_phone_fallback
    safe_sender = html.escape(sender_name)

    msg = unwrap_wa_message(event.Message)
    if msg is None:
        return

    raw_text = ""
    is_forwarded = False
    italic_markers: list[str] = []
    raw_html_blocks: list[str] = []

    media_kind: str | None = None
    file_size = 0
    filename = "attachment"

    # --- Определение типа сообщения ---
    if has_field(msg, "extendedTextMessage"):
        ext = msg.extendedTextMessage
        raw_text = (ext.text or "").strip()
        is_forwarded = check_is_forwarded(ext)

    elif getattr(msg, "conversation", ""):
        raw_text = msg.conversation.strip()

    elif has_field(msg, "imageMessage"):
        img = msg.imageMessage
        media_kind = "photo"
        raw_text = (img.caption or "").strip()
        is_forwarded = check_is_forwarded(img)
        file_size = int(getattr(img, "fileLength", 0) or 0)
        filename = f"photo_{msg_id or 'wa'}.jpg"

    elif has_field(msg, "videoMessage"):
        vid = msg.videoMessage
        media_kind = "video"
        raw_text = (vid.caption or "").strip()
        is_forwarded = check_is_forwarded(vid)
        file_size = int(getattr(vid, "fileLength", 0) or 0)
        filename = f"video_{msg_id or 'wa'}.mp4"

    elif has_field(msg, "documentMessage"):
        doc = msg.documentMessage
        media_kind = "document"
        raw_text = (doc.caption or "").strip()
        is_forwarded = check_is_forwarded(doc)
        file_size = int(getattr(doc, "fileLength", 0) or 0)
        filename = (getattr(doc, "fileName", "") or "").strip() or f"file_{msg_id or 'wa'}"

    elif has_field(msg, "audioMessage"):
        aud = msg.audioMessage
        is_ptt = bool(getattr(aud, "ptt", False))
        media_kind = "voice" if is_ptt else "document"
        is_forwarded = check_is_forwarded(aud)
        file_size = int(getattr(aud, "fileLength", 0) or 0)
        filename = f"voice_{msg_id or 'wa'}.ogg" if is_ptt else f"audio_{msg_id or 'wa'}.mp3"

    elif has_field(msg, "stickerMessage"):
        stk = msg.stickerMessage
        is_forwarded = check_is_forwarded(stk)
        italic_markers.append("[Стикер]")

    elif has_field(msg, "contactMessage"):
        cnt = msg.contactMessage
        is_forwarded = check_is_forwarded(cnt)
        italic_markers.append(format_wa_contact(cnt))

    elif has_field(msg, "contactsArrayMessage"):
        cnt_arr = msg.contactsArrayMessage
        is_forwarded = check_is_forwarded(cnt_arr)
        for c in getattr(cnt_arr, "contacts", []) or []:
            italic_markers.append(format_wa_contact(c))

    elif has_field(msg, "pollCreationMessage"):
        poll = msg.pollCreationMessage
        is_forwarded = check_is_forwarded(poll)
        raw_html_blocks.append(format_wa_poll(poll))

    elif has_field(msg, "pollCreationMessageV2"):
        poll = msg.pollCreationMessageV2
        is_forwarded = check_is_forwarded(poll)
        raw_html_blocks.append(format_wa_poll(poll))

    elif has_field(msg, "pollCreationMessageV3"):
        poll = msg.pollCreationMessageV3
        is_forwarded = check_is_forwarded(poll)
        raw_html_blocks.append(format_wa_poll(poll))

    elif (
        has_field(msg, "senderKeyDistributionMessage")
        or has_field(msg, "protocolMessage")
        or has_field(msg, "reactionMessage")
        or has_field(msg, "pollUpdateMessage")
        or has_field(msg, "keepInChatMessage")
        or has_field(msg, "albumMessage")
    ):
        return

    else:
        fields = [f[0].name for f in msg.ListFields()] if hasattr(msg, "ListFields") else []
        logger.warning("Нераспознанный формат сообщения WA. Поля: %s", fields)
        return

    # Фиксируем msg_id как обработанный ТОЛЬКО после подтверждения, что внутри есть контент
    mark_id_processed(msg_id)

    # --- Сборка текста сообщения ---
    body_parts: list[str] = []
    if raw_text:
        body_parts.append(html.escape(raw_text))
    for marker in italic_markers:
        body_parts.append(f"<i>{html.escape(marker)}</i>")
    for block in raw_html_blocks:
        body_parts.append(block)

    if is_forwarded:
        header = f"<b>{safe_sender}</b>\n<i>пересланное сообщение</i>"
    else:
        header = f"<b>{safe_sender}</b>"

    base_body = f"{header}\n" + "\n".join(body_parts) if body_parts else header

    # Случай А: сообщение без скачиваемого медиафайла
    if media_kind is None:
        if not body_parts:
            return
        try:
            await send_text_to_topic(topic_id, base_body, raw_text_for_preview=raw_text)
            logger.info(
                "Переслано сообщение из WA %s в тему TG %s от %s",
                chat_jid,
                topic_id,
                sender_name,
            )
        except Exception as exc:
            logger.error("Ошибка отправки текста из WA в Telegram: %s", exc)
        return

    # Случай Б: сообщение содержит медиафайл (проверяем лимит 48 МБ ДО скачивания)
    if file_size > MAX_FILE_SIZE_BYTES:
        logger.warning(
            "Вложение из WA (%s байт) превышает лимит 50 МБ — пропущено.", file_size
        )
        stub_html = f"<i>{html.escape(OVERSIZE_STUB)}</i>"
        try:
            await send_text_to_topic(
                topic_id,
                f"{base_body}\n\n{stub_html}",
                raw_text_for_preview=raw_text,
            )
        except Exception as exc:
            logger.error("Ошибка отправки заглушки о размере в Telegram: %s", exc)
        return

    try:
        media_bytes: bytes = await client.download_any(msg)
        if not media_bytes:
            raise RuntimeError("Пустой ответ при скачивании медиа из WhatsApp")

        if len(media_bytes) > MAX_FILE_SIZE_BYTES:
            stub_html = f"<i>{html.escape(OVERSIZE_STUB)}</i>"
            await send_text_to_topic(
                topic_id,
                f"{base_body}\n\n{stub_html}",
                raw_text_for_preview=raw_text,
            )
            return

        # Фото, видео и документы складываем в буфер на 1.5 сек для склейки в альбом
        if media_kind in ("photo", "video", "document"):
            buffer_key = f"{chat_jid}:{sender_jid or 'unknown'}"
            has_caption_text = bool(body_parts)
            WA_ALBUM_BUFFERS.setdefault(buffer_key, []).append(
                (media_bytes, filename, media_kind, base_body, has_caption_text, raw_text, sender_name)
            )
            old_task = WA_ALBUM_TASKS.get(buffer_key)
            if old_task and not old_task.done():
                old_task.cancel()
            WA_ALBUM_TASKS[buffer_key] = asyncio.create_task(
                _flush_wa_album_after_delay(buffer_key, topic_id)
            )
            return

        # Голосовые (voice) отправляем сразу без группировки
        with tempfile.TemporaryDirectory(prefix="wa_bridge_") as tmp_dir:
            safe_name = Path(filename).name
            local_file = Path(tmp_dir) / safe_name
            local_file.write_bytes(media_bytes)

            await send_media_to_topic(
                topic_id=topic_id,
                file_path=local_file,
                media_kind=media_kind,
                caption=base_body,
            )
            logger.info(
                "Переслано голосовое из WA %s в тему TG %s от %s",
                chat_jid,
                topic_id,
                sender_name,
            )

    except (TelegramEntityTooLarge, TelegramBadRequest) as exc:
        if "too big" in str(exc).lower() or "entity too large" in str(exc).lower():
            stub_html = f"<i>{html.escape(OVERSIZE_STUB)}</i>"
            await send_text_to_topic(
                topic_id,
                f"{base_body}\n\n{stub_html}",
                raw_text_for_preview=raw_text,
            )
        else:
            logger.error("Ошибка Telegram API при отправке медиа из WA: %s", exc)
    except Exception as exc:
        logger.error("Сбой при скачивании/отправке вложения из WA: %s", exc)
        try:
            await send_text_to_topic(
                topic_id,
                f"{base_body}\n\n<i>[Не удалось загрузить вложение из WhatsApp]</i>",
                raw_text_for_preview=raw_text,
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------
async def main() -> None:
    logger.info("Запуск моста WhatsApp -> Telegram (режим строгого чтения в WA)...")
    try:
        await wa_client.connect()
        await wa_client.idle()
    finally:
        await tg_bot.session.close()
        logger.info("Сессия Telegram-бота закрыта.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановка скрипта WhatsApp пользователем.")