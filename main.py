import asyncio
import html
import logging
import os
import re
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Any

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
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
from aiogram.types import Message as TgMessage
from dotenv import load_dotenv
from pymax import Client, Message
from pymax.types.domain import FileAttachment, PhotoAttachment

try:
    from pymax.types.domain import VideoAttachment
except ImportError:
    VideoAttachment = None  # type: ignore

try:
    from pymax.types.domain import AudioAttachment
except ImportError:
    AudioAttachment = None  # type: ignore

# ---------------------------------------------------------------------------
# Логирование
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("max_to_tg_bridge")


def normalize_proxy_url(raw_url: str) -> str:
    """Нормализует адрес прокси (поддерживает http://, https://, socks4://, socks5://)."""
    url = raw_url.strip()
    if not url or url.lower() in ("direct", "none", "off"):
        return ""
    if "://" not in url:
        url = f"http://{url}"
    return url


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------
load_dotenv()

MAX_PHONE = os.getenv("MAX_PHONE", "").strip()
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_GROUP_ID_RAW = os.getenv("TG_GROUP_ID", "").strip()
TG_PROXY_URL = normalize_proxy_url(os.getenv("TG_PROXY_URL", ""))
TG_PING_TOPIC_ID_RAW = os.getenv("TG_PING_TOPIC_ID", "").strip()

if not MAX_PHONE or not TG_BOT_TOKEN or not TG_GROUP_ID_RAW:
    raise RuntimeError(
        "Не заполнены обязательные переменные MAX_PHONE, TG_BOT_TOKEN или TG_GROUP_ID в .env"
    )

TG_GROUP_ID = int(TG_GROUP_ID_RAW)
TG_PING_TOPIC_ID = int(TG_PING_TOPIC_ID_RAW) if TG_PING_TOPIC_ID_RAW else None

MAX_FILE_SIZE_BYTES = 48 * 1024 * 1024
OVERSIZE_STUB = "[Вложение не переслано: размер файла превышает лимит 50 МБ]"
TG_CAPTION_LIMIT = 1000
TG_MESSAGE_LIMIT = 4000
URL_REGEX = re.compile(r"https?://[^\s<>\"']+")


def load_routes() -> dict[int, int]:
    """Собирает словарь маршрутизации {max_chat_id: tg_topic_id} из .env (до 20 групп)."""
    routes: dict[int, int] = {}

    single_max = os.getenv("MAX_GROUP_ID", "").strip()
    single_topic = os.getenv("TG_TOPIC_ID", "").strip()
    if single_max and single_topic:
        routes[int(single_max)] = int(single_topic)

    for idx in range(1, 21):
        max_id_str = os.getenv(f"MAX_GROUP_{idx}_ID", "").strip()
        topic_id_str = os.getenv(f"TG_TOPIC_{idx}_ID", "").strip()
        if max_id_str and topic_id_str:
            routes[int(max_id_str)] = int(topic_id_str)
    return routes


ROUTES = load_routes()

# ---------------------------------------------------------------------------
# Инициализация клиентов (MAX — строго только чтение)
# ---------------------------------------------------------------------------
max_client = Client(
    phone=MAX_PHONE,
    work_dir="cache",
    session_name="main.db",
)

tg_session = AiohttpSession(proxy=TG_PROXY_URL) if TG_PROXY_URL else None
tg_bot = Bot(
    token=TG_BOT_TOKEN,
    session=tg_session,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)

tg_router = Router()
dp = Dispatcher()
dp.include_router(tg_router)

USER_NAME_CACHE: dict[int, str] = {}
SELF_USER_ID: int | None = None

PROCESSED_MESSAGES: OrderedDict[tuple[int, int], bool] = OrderedDict()
MAX_PROCESSED_CACHE = 2000


class FileTooLargeError(Exception):
    """Исключение при превышении лимита 50 МБ."""


def is_duplicate_message(chat_id: int, message_id: int | None) -> bool:
    """Проверяет, было ли сообщение уже обработано."""
    if message_id is None:
        return False
    key = (chat_id, message_id)
    if key in PROCESSED_MESSAGES:
        return True
    PROCESSED_MESSAGES[key] = True
    if len(PROCESSED_MESSAGES) > MAX_PROCESSED_CACHE:
        PROCESSED_MESSAGES.popitem(last=False)
    return False


async def resolve_sender_name(client: Client, sender_id: int | None) -> str:
    """Получает отображаемое имя отправителя из MAX с кэшированием."""
    if sender_id is None:
        return "Неизвестный отправитель"

    if sender_id in USER_NAME_CACHE:
        return USER_NAME_CACHE[sender_id]

    try:
        user = await client.get_user(sender_id)
        if user and getattr(user, "names", None):
            name_obj = user.names[0]
            first = getattr(name_obj, "first_name", "") or ""
            last = getattr(name_obj, "last_name", "") or ""
            full_name = f"{first} {last}".strip() or getattr(name_obj, "name", "") or ""
            if full_name:
                USER_NAME_CACHE[sender_id] = full_name
                return full_name
    except Exception as exc:
        logger.warning("Не удалось получить имя пользователя %s: %s", sender_id, exc)

    fallback = f"Пользователь {sender_id}"
    USER_NAME_CACHE[sender_id] = fallback
    return fallback


def build_link_preview_options(raw_text: str) -> LinkPreviewOptions:
    """Включает предпросмотр только для первой ссылки в тексте (если ссылки есть)."""
    urls = URL_REGEX.findall(raw_text)
    if not urls:
        return LinkPreviewOptions(is_disabled=True)
    return LinkPreviewOptions(is_disabled=False, url=urls[0])


def extract_best_video_url(video_info: Any) -> str | None:
    """Извлекает прямую ссылку на MP4 максимального качества из ответа get_video_by_id."""
    if video_info is None:
        return None

    if hasattr(video_info, "model_dump"):
        data = video_info.model_dump(exclude_none=True)
    elif isinstance(video_info, dict):
        data = video_info
    else:
        data = getattr(video_info, "__dict__", {})

    preferred_keys = (
        "MP4_1080",
        "MP4_720",
        "MP4_480",
        "MP4_360",
        "MP4_240",
        "MP4_144",
        "url",
        "external",
    )
    for key in preferred_keys:
        val = data.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val

    for val in data.values():
        if isinstance(val, str) and val.startswith("http"):
            return val

    return None


async def download_url_to_file(
    session: aiohttp.ClientSession,
    url: str,
    dest_path: Path,
) -> Path:
    """Скачивает файл по URL с контролем размера (не более 48 МБ)."""
    timeout = aiohttp.ClientTimeout(total=120)
    async with session.get(url, timeout=timeout) as resp:
        resp.raise_for_status()

        content_length = resp.headers.get("Content-Length")
        if content_length and int(content_length) > MAX_FILE_SIZE_BYTES:
            raise FileTooLargeError(f"Content-Length {content_length} > {MAX_FILE_SIZE_BYTES}")

        downloaded = 0
        with dest_path.open("wb") as f:
            async for chunk in resp.content.iter_chunked(64 * 1024):
                downloaded += len(chunk)
                if downloaded > MAX_FILE_SIZE_BYTES:
                    raise FileTooLargeError(f"Downloaded > {MAX_FILE_SIZE_BYTES} bytes")
                f.write(chunk)

    return dest_path


def split_text_chunks(text: str, limit: int = TG_MESSAGE_LIMIT) -> list[str]:
    """Разбивает длинный текст на части, не превышающие лимит Telegram."""
    if len(text) <= limit:
        return [text]
    return [text[i : i + limit] for i in range(0, len(text), limit)]


async def send_text_to_topic(
    topic_id: int,
    formatted_text: str,
    raw_text_for_preview: str = "",
) -> None:
    """Отправляет текстовое сообщение в конкретную тему Telegram."""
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
    """Отправляет медиафайл в конкретную тему Telegram."""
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


# ---------------------------------------------------------------------------
# Форматирование специальных вложений (контакты, опросы, пересылки)
# ---------------------------------------------------------------------------
def format_contact_stub(attach: Any) -> str:
    """Формирует заглушку для контакта со скрытым номером телефона."""
    first = getattr(attach, "first_name", None) or ""
    last = getattr(attach, "last_name", None) or ""
    full_name = f"{first} {last}".strip() or getattr(attach, "name", None) or ""

    if not full_name:
        vcf_body = getattr(attach, "vcf_body", None)
        if isinstance(vcf_body, str):
            for line in vcf_body.splitlines():
                if line.upper().startswith("FN:"):
                    full_name = line.split(":", 1)[1].strip()
                    break

    if full_name:
        return f"[Контакт: {full_name}, номер телефона скрыт]"
    return "[Контакт: номер телефона скрыт]"

async def format_control_stub(attach: Any, client: Client) -> str:
    """Формирует текстовую пометку для системного события группы (ControlAttachment)."""
    raw_event = (
        getattr(attach, "event", None)
        or getattr(attach, "action", None)
        or getattr(attach, "control_type", None)
        or ""
    )
    if hasattr(raw_event, "value"):
        raw_event = raw_event.value
    event = str(raw_event).strip().lower()

    raw_user_ids = getattr(attach, "user_ids", None)
    single_user_id = getattr(attach, "user_id", None)

    target_ids: list[int] = []
    if isinstance(raw_user_ids, (list, tuple)):
        target_ids.extend(int(uid) for uid in raw_user_ids if uid is not None)
    elif single_user_id is not None:
        target_ids.append(int(single_user_id))

    target_names: list[str] = []
    for uid in target_ids:
        target_names.append(await resolve_sender_name(client, uid))
    targets_str = ", ".join(target_names)

    new_title = str(getattr(attach, "title", None) or "").strip()

    if event == "remove":
        return (
            f"[Исключил(а) из группы: {targets_str}]"
            if targets_str
            else "[Исключение участника из группы]"
        )
    if event == "add":
        return (
            f"[Добавил(а) в группу: {targets_str}]"
            if targets_str
            else "[Добавление участника в группу]"
        )
    if event == "leave":
        return "[Вышел(ла) из группы]"
    if event == "joinbylink":
        return "[Присоединился(ась) по ссылке]"
    if event == "title":
        return (
            f"[Название группы изменено на «{new_title}»]"
            if new_title
            else "[Изменено название группы]"
        )
    if event == "icon":
        return "[Обновлено фото группы]"
    if event in ("pin", "unpin"):
        return "[Закреплено сообщение]" if event == "pin" else "[Откреплено сообщение]"
    if event == "new":
        return "[Группа создана]"

    if targets_str:
        return f"[Системное уведомление группы: {targets_str}]"
    return "[Системное уведомление группы]"

def format_poll_html(attach: Any) -> tuple[str, str]:
    """Форматирует опрос в HTML по заданному шаблону."""
    poll_obj = getattr(attach, "poll", None) or attach

    question = ""
    for attr in ("question", "title", "text", "name"):
        val = getattr(poll_obj, attr, None) or getattr(attach, attr, None)
        if isinstance(val, str) and val.strip():
            question = val.strip()
            break

    raw_options = None
    for attr in ("options", "answers", "variants", "choices"):
        val = getattr(poll_obj, attr, None) or getattr(attach, attr, None)
        if isinstance(val, (list, tuple)) and val:
            raw_options = val
            break

    options: list[str] = []
    for opt in raw_options or []:
        if isinstance(opt, str):
            opt_text = opt.strip()
        elif isinstance(opt, dict):
            opt_text = str(
                opt.get("text") or opt.get("name") or opt.get("title") or ""
            ).strip()
        else:
            opt_text = str(
                getattr(opt, "text", None)
                or getattr(opt, "name", None)
                or getattr(opt, "title", None)
                or ""
            ).strip()
        if opt_text:
            options.append(opt_text)

    lines = ["<i>[Опрос]</i>"]
    if question:
        lines.append(f"\n<i><u>{html.escape(question)}</u></i>")
    if options:
        opts_html = "\n".join(f"<i>- {html.escape(opt)}</i>" for opt in options)
        lines.append(f"\n{opts_html}")

    return "\n".join(lines), question


def extract_forwarded_payload(
    message: Message,
) -> tuple[bool, str, list[Any], tuple[int | None, int | None]]:
    """Извлекает текст и вложения из пересланного сообщения (message.link)."""
    raw_text = (message.text or "").strip()
    attaches = list(getattr(message, "attaches", None) or [])
    link = getattr(message, "link", None)

    if link is None:
        return False, raw_text, attaches, (None, None)

    link_type = str(getattr(link, "type", "") or "").upper()
    linked_msg = getattr(link, "message", None)

    is_forward = ("FORWARD" in link_type) or (
        linked_msg is not None and not raw_text and not attaches
    )

    if not is_forward:
        return False, raw_text, attaches, (None, None)

    fwd_text = ""
    fwd_attaches: list[Any] = []
    fb_chat_id: int | None = getattr(link, "chat_id", None)
    fb_msg_id: int | None = None

    if linked_msg is not None:
        fwd_text = (getattr(linked_msg, "text", None) or "").strip()
        fwd_attaches = list(getattr(linked_msg, "attaches", None) or [])
        fb_chat_id = getattr(linked_msg, "chat_id", None) or fb_chat_id
        fb_msg_id = getattr(linked_msg, "id", None)

    text_parts = [part for part in (raw_text, fwd_text) if part]
    combined_text = "\n\n".join(text_parts)
    combined_attaches = attaches + fwd_attaches

    return True, combined_text, combined_attaches, (fb_chat_id, fb_msg_id)


# ---------------------------------------------------------------------------
# Обработчик проверки аптайма в Telegram ("пинг" -> "В сети")
# ---------------------------------------------------------------------------
@tg_router.message(F.chat.id == TG_GROUP_ID, F.text)
async def handle_tg_ping(message: TgMessage) -> None:
    if TG_PING_TOPIC_ID is None or not message.text:
        return

    current_topic_id = message.message_thread_id or 1
    if current_topic_id != TG_PING_TOPIC_ID:
        return

    if message.text.strip().lower() == "пинг":
        try:
            await message.answer("В сети")
            logger.info("Ответил 'В сети' на пинг в теме TG %s", TG_PING_TOPIC_ID)
        except Exception as exc:
            logger.error("Ошибка ответа на пинг в Telegram: %s", exc)


# ---------------------------------------------------------------------------
# Обработчики событий MAX (СТРОГО ТОЛЬКО ЧТЕНИЕ!)
# ---------------------------------------------------------------------------
@max_client.on_start()
async def on_max_start(client: Client) -> None:
    global SELF_USER_ID

    if client.me and getattr(client.me, "contact", None):
        SELF_USER_ID = client.me.contact.id

    logger.info("Успешный вход в MAX! Ваш User ID: %s", SELF_USER_ID)
    logger.info("Прокси Telegram: %s", TG_PROXY_URL or "отключен (напрямую)")
    logger.info("Активных маршрутов (MAX -> TG Topic): %d", len(ROUTES))
    for m_id, t_id in ROUTES.items():
        logger.info("  Маршрут: MAX chat_id=%s -> TG topic_id=%s", m_id, t_id)

    try:
        chats = await client.fetch_chats()
        logger.info("=== Список доступных чатов и групп в MAX ===")
        for chat in chats or []:
            c_id = getattr(chat, "id", None)
            c_title = getattr(chat, "title", None) or "(личный чат / без названия)"
            logger.info("  ID: %s | Название: %s", c_id, c_title)
        logger.info("=============================================")
    except Exception as exc:
        logger.error("Ошибка при получении списка чатов MAX: %s", exc)


@max_client.on_message()
async def on_max_message(message: Message, client: Client) -> None:
    if message.chat_id is None or message.chat_id not in ROUTES:
        return

    if is_duplicate_message(message.chat_id, getattr(message, "id", None)):
        return

    if SELF_USER_ID is not None and message.sender == SELF_USER_ID:
        return

    topic_id = ROUTES[message.chat_id]
    sender_name = await resolve_sender_name(client, message.sender)
    safe_sender = html.escape(sender_name)

    is_forwarded, raw_text, attaches, (fb_chat_id, fb_msg_id) = extract_forwarded_payload(
        message
    )

    media_attaches: list[Any] = []
    italic_markers: list[str] = []
    raw_html_blocks: list[str] = []
    poll_questions: list[str] = []

    for attach in attaches:
        attach_type = type(attach).__name__

        if attach_type == "ShareAttachment":
            share_url = getattr(attach, "url", None)
            if not raw_text and isinstance(share_url, str) and share_url:
                raw_text = share_url
            continue

        if attach_type == "StickerAttachment" or hasattr(attach, "sticker_id"):
            italic_markers.append("[Стикер]")
            continue

        if attach_type == "ContactAttachment":
            italic_markers.append(format_contact_stub(attach))
            continue

        if attach_type == "ControlAttachment":
            italic_markers.append(await format_control_stub(attach, client))
            continue
        
        if attach_type == "PollAttachment" or hasattr(attach, "poll"):
            poll_html, poll_q = format_poll_html(attach)
            raw_html_blocks.append(poll_html)
            if poll_q:
                poll_questions.append(poll_q)
            continue

        media_attaches.append(attach)

    if raw_text and raw_text in poll_questions:
        raw_text = ""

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

    if not media_attaches:
        if not body_parts:
            return
        try:
            await send_text_to_topic(topic_id, base_body, raw_text_for_preview=raw_text)
            logger.info(
                "Переслано сообщение из MAX %s в тему TG %s от %s",
                message.chat_id,
                topic_id,
                sender_name,
            )
        except Exception as exc:
            logger.error("Ошибка отправки текста в Telegram: %s", exc)
        return

    oversize_detected = False
    sent_media_count = 0
    caption_used = False

    if len(base_body) > TG_CAPTION_LIMIT:
        try:
            await send_text_to_topic(topic_id, base_body, raw_text_for_preview=raw_text)
            caption_used = True
        except Exception as exc:
            logger.error("Ошибка отправки длинного текста в Telegram: %s", exc)

    connector = aiohttp.TCPConnector(ssl=False)

    with tempfile.TemporaryDirectory(prefix="max_bridge_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        downloaded_items: list[tuple[Path, str]] = []

        async with aiohttp.ClientSession(connector=connector) as http_session:
            for idx, attach in enumerate(media_attaches, start=1):
                download_url: str | None = None
                media_kind = "document"
                filename = f"attachment_{idx}"

                try:
                    if isinstance(attach, PhotoAttachment):
                        media_kind = "photo"
                        download_url = getattr(attach, "base_url", None)
                        filename = f"photo_{getattr(attach, 'photo_id', idx)}.jpg"

                    elif isinstance(attach, FileAttachment):
                        media_kind = "document"
                        file_size = getattr(attach, "size", None)
                        if isinstance(file_size, int) and file_size > MAX_FILE_SIZE_BYTES:
                            raise FileTooLargeError(f"Metadata size {file_size} > 48MB")

                        try:
                            file_info = await client.get_file_by_id(
                                chat_id=message.chat_id,
                                message_id=message.id,
                                file_id=attach.file_id,
                            )
                        except Exception:
                            if fb_chat_id and fb_msg_id:
                                file_info = await client.get_file_by_id(
                                    chat_id=fb_chat_id,
                                    message_id=fb_msg_id,
                                    file_id=attach.file_id,
                                )
                            else:
                                raise

                        download_url = getattr(file_info, "url", None)
                        orig_name = getattr(attach, "name", None) or getattr(
                            file_info, "name", None
                        )
                        filename = orig_name or f"file_{attach.file_id}"

                    elif (VideoAttachment and isinstance(attach, VideoAttachment)) or hasattr(
                        attach, "video_id"
                    ):
                        media_kind = "video"
                        video_id = getattr(attach, "video_id")
                        try:
                            video_info = await client.get_video_by_id(
                                chat_id=message.chat_id,
                                message_id=message.id,
                                video_id=video_id,
                            )
                        except Exception:
                            if fb_chat_id and fb_msg_id:
                                video_info = await client.get_video_by_id(
                                    chat_id=fb_chat_id,
                                    message_id=fb_msg_id,
                                    video_id=video_id,
                                )
                            else:
                                raise

                        download_url = extract_best_video_url(video_info)
                        filename = f"video_{video_id}.mp4"

                    elif (AudioAttachment and isinstance(attach, AudioAttachment)) or hasattr(
                        attach, "audio_id"
                    ):
                        media_kind = "voice"
                        audio_id = getattr(attach, "audio_id", idx)
                        download_url = getattr(attach, "url", None) or getattr(
                            attach, "base_url", None
                        )
                        if not download_url and hasattr(attach, "audio_id"):
                            try:
                                f_info = await client.get_file_by_id(
                                    chat_id=message.chat_id,
                                    message_id=message.id,
                                    file_id=audio_id,
                                )
                                download_url = getattr(f_info, "url", None)
                            except Exception:
                                v_info = await client.get_video_by_id(
                                    chat_id=message.chat_id,
                                    message_id=message.id,
                                    video_id=audio_id,
                                )
                                download_url = extract_best_video_url(v_info)
                        filename = f"voice_{audio_id}.ogg"

                    else:
                        logger.warning(
                            "Неподдерживаемый тип вложения: %s", type(attach).__name__
                        )
                        continue

                    if not download_url:
                        logger.warning("Не удалось получить URL для вложения #%d", idx)
                        continue

                    safe_filename = Path(filename).name
                    local_file = tmp_path / f"{idx}_{safe_filename}"
                    await download_url_to_file(http_session, download_url, local_file)
                    downloaded_items.append((local_file, media_kind))

                except (FileTooLargeError, TelegramEntityTooLarge):
                    oversize_detected = True
                    logger.warning(
                        "Вложение #%d из чата %s превышает лимит 50 МБ — пропущено.",
                        idx,
                        message.chat_id,
                    )
                except Exception as exc:
                    logger.error(
                        "Сбой при скачивании вложения #%d из MAX %s: %s",
                        idx,
                        message.chat_id,
                        exc,
                    )

        visual_items = [item for item in downloaded_items if item[1] in ("photo", "video")]
        doc_items = [item for item in downloaded_items if item[1] == "document"]
        voice_items = [item for item in downloaded_items if item[1] == "voice"]

        for group in (visual_items, doc_items):
            if not group:
                continue
            try:
                caption = base_body if not caption_used else None
                await send_media_group_to_topic(topic_id, group, caption=caption)
                caption_used = True
                sent_media_count += len(group)
                logger.info(
                    "Переслано вложений (%d шт.) из MAX %s в тему TG %s от %s",
                    len(group),
                    message.chat_id,
                    topic_id,
                    sender_name,
                )
            except (TelegramEntityTooLarge, TelegramBadRequest) as exc:
                if "too big" in str(exc).lower() or "entity too large" in str(exc).lower():
                    oversize_detected = True
                    logger.warning("Telegram отклонил большой файл в группе: %s", exc)
                else:
                    logger.error("Ошибка Telegram API при отправке группы медиа: %s", exc)
            except Exception as exc:
                logger.error("Ошибка отправки альбома в Telegram: %s", exc)

        for v_path, v_kind in voice_items:
            try:
                caption = base_body if not caption_used else None
                await send_media_to_topic(topic_id, v_path, v_kind, caption=caption)
                caption_used = True
                sent_media_count += 1
                logger.info(
                    "Переслано голосовое из MAX %s в тему TG %s от %s",
                    message.chat_id,
                    topic_id,
                    sender_name,
                )
            except Exception as exc:
                logger.error("Ошибка отправки голосового в Telegram: %s", exc)

    if oversize_detected:
        stub_html = f"<i>{html.escape(OVERSIZE_STUB)}</i>"
        final_text = f"{base_body}\n\n{stub_html}" if not caption_used else stub_html
        try:
            await send_text_to_topic(topic_id, final_text, raw_text_for_preview=raw_text)
        except Exception as exc:
            logger.error("Ошибка отправки заглушки о превышении размера: %s", exc)
    elif sent_media_count == 0 and not caption_used:
        try:
            await send_text_to_topic(
                topic_id,
                f"{base_body}\n\n<i>[Не удалось загрузить вложение из MAX]</i>",
                raw_text_for_preview=raw_text,
            )
        except Exception as exc:
            logger.error("Ошибка отправки резервного текста в Telegram: %s", exc)

def patch_pymax_sticker_validation() -> None:
    """
    Обходит баг валидации в pymax: сервер MAX может присылать вложения
    типа STICKER без поля 'time', из-за чего падает LoginResponse.
    """
    try:
        import sys
        from pydantic import BaseModel
        from pymax.types.domain import StickerAttachment

        if "time" in StickerAttachment.model_fields:
            StickerAttachment.model_fields["time"].default = 0
            StickerAttachment.model_fields["time"].annotation = int | None
            StickerAttachment.model_rebuild(force=True)

        for mod_name, mod in list(sys.modules.items()):
            if not mod_name.startswith("pymax") or mod is None:
                continue
            for attr in vars(mod).values():
                if (
                    isinstance(attr, type)
                    and issubclass(attr, BaseModel)
                    and attr is not BaseModel
                    and getattr(attr, "__module__", "").startswith("pymax")
                ):
                    try:
                        attr.model_rebuild(force=True)
                    except Exception:
                        pass
    except Exception as exc:
        logger.warning("Не удалось пересобрать схемы StickerAttachment: %s", exc)

    try:
        import pymax.api.response as pymax_resp

        orig_require = getattr(pymax_resp, "require_payload_model", None)
        if callable(orig_require):

            def _fix_sticker_payload(obj: Any) -> None:
                if isinstance(obj, dict):
                    if obj.get("_type") == "STICKER" and obj.get("time") is None:
                        obj["time"] = 0
                    for v in obj.values():
                        _fix_sticker_payload(v)
                elif isinstance(obj, list):
                    for item in obj:
                        _fix_sticker_payload(item)

            def _patched_require_payload_model(response: Any, model: Any) -> Any:
                payload = getattr(response, "payload", None)
                if payload is not None:
                    _fix_sticker_payload(payload)
                return orig_require(response, model)

            pymax_resp.require_payload_model = _patched_require_payload_model
    except Exception as exc:
        logger.warning("Не удалось пропатчить require_payload_model: %s", exc)

# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------
async def main() -> None:
    patch_pymax_sticker_validation()
    logger.info("Запуск моста MAX -> Telegram (режим строгого чтения в MAX)...")
    tasks = [asyncio.create_task(max_client.start(), name="max_client")]

    if TG_PING_TOPIC_ID is not None:
        logger.info(
            "Мониторинг команды 'пинг' включён для темы TG topic_id=%s",
            TG_PING_TOPIC_ID,
        )
        tasks.append(
            asyncio.create_task(
                dp.start_polling(
                    tg_bot,
                    handle_signals=False,
                    allowed_updates=["message"],
                ),
                name="tg_polling",
            )
        )

    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await tg_bot.session.close()
        logger.info("Сессия Telegram-бота закрыта.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановка скрипта пользователем.")