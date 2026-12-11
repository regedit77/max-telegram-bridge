import asyncio
import html
import logging
import os
import re
import sys
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Any

import aiohttp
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
from dotenv import load_dotenv
from vkbottle import VKAPIError
from vkbottle.user import Message, User

# ---------------------------------------------------------------------------
# Логирование
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("vk_to_tg_bridge")


def normalize_proxy_url(raw_url: str) -> str:
    """Нормализует адрес прокси для Telegram (http://, https://, socks4://, socks5://)."""
    url = raw_url.strip()
    if not url or url.lower() in ("direct", "none", "off"):
        return ""
    if "://" not in url:
        url = f"http://{url}"
    return url


def parse_vk_peer_id(raw_value: str) -> int:
    """
    Приводит ID беседы VK к стандартному peer_id (2000000000 + chat_id).
    Принимает форматы: '2000000042', 'c42', '42'.
    """
    val = raw_value.strip().lower()
    if val.startswith("c"):
        val = val[1:]
    num = int(val)
    if 0 < num < 2_000_000_000:
        return 2_000_000_000 + num
    return num


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------
load_dotenv()

VK_TOKEN = os.getenv("VK_TOKEN", "").strip()
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_GROUP_ID_RAW = os.getenv("TG_GROUP_ID", "").strip()
TG_PROXY_URL = normalize_proxy_url(os.getenv("TG_PROXY_URL", ""))

if not VK_TOKEN or not TG_BOT_TOKEN or not TG_GROUP_ID_RAW:
    raise RuntimeError(
        "Не заполнены обязательные переменные VK_TOKEN, TG_BOT_TOKEN или TG_GROUP_ID в .env"
    )

TG_GROUP_ID = int(TG_GROUP_ID_RAW)

MAX_FILE_SIZE_BYTES = 48 * 1024 * 1024
OVERSIZE_STUB = "[Вложение не переслано: размер файла превышает лимит 50 МБ]"
TG_CAPTION_LIMIT = 1000
TG_MESSAGE_LIMIT = 4000
URL_REGEX = re.compile(r"https?://[^\s<>\"']+")
VK_PEER_OFFSET = 2_000_000_000


def load_vk_routes() -> dict[int, int]:
    """Собирает словарь маршрутизации {vk_peer_id: tg_topic_id} из .env (до 20 бесед)."""
    routes: dict[int, int] = {}

    single_chat = os.getenv("VK_CHAT_ID", "").strip()
    single_topic = os.getenv("TG_VK_TOPIC_ID", "").strip()
    if single_chat and single_topic:
        routes[parse_vk_peer_id(single_chat)] = int(single_topic)

    for idx in range(1, 21):
        chat_str = os.getenv(f"VK_CHAT_{idx}_ID", "").strip()
        topic_str = os.getenv(f"TG_VK_TOPIC_{idx}_ID", "").strip()
        if chat_str and topic_str:
            routes[parse_vk_peer_id(chat_str)] = int(topic_str)

    return routes


VK_ROUTES = load_vk_routes()

# ---------------------------------------------------------------------------
# Инициализация клиентов (VK — строго прямое соединение и только чтение)
# ---------------------------------------------------------------------------
vk_user = User(token=VK_TOKEN)

tg_session = AiohttpSession(proxy=TG_PROXY_URL) if TG_PROXY_URL else None
tg_bot = Bot(
    token=TG_BOT_TOKEN,
    session=tg_session,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)

NAME_CACHE: dict[int, str] = {}
SELF_VK_ID: int | None = None

PROCESSED_MESSAGES: OrderedDict[tuple[int, int], bool] = OrderedDict()
MAX_PROCESSED_CACHE = 2000


class FileTooLargeError(Exception):
    """Исключение при превышении лимита 50 МБ."""


def is_duplicate_message(peer_id: int, message_id: int | None) -> bool:
    if not message_id:
        return False
    key = (peer_id, message_id)
    if key in PROCESSED_MESSAGES:
        return True
    PROCESSED_MESSAGES[key] = True
    if len(PROCESSED_MESSAGES) > MAX_PROCESSED_CACHE:
        PROCESSED_MESSAGES.popitem(last=False)
    return False


async def resolve_sender_name(sender_id: int | None) -> str:
    """Получает имя пользователя или название сообщества VK с кэшированием."""
    if sender_id is None:
        return "Неизвестный отправитель"

    if sender_id in NAME_CACHE:
        return NAME_CACHE[sender_id]

    try:
        if sender_id > 0:
            users = await vk_user.api.users.get(user_ids=[sender_id])
            if users:
                first = getattr(users[0], "first_name", "") or ""
                last = getattr(users[0], "last_name", "") or ""
                full_name = f"{first} {last}".strip()
                if full_name:
                    NAME_CACHE[sender_id] = full_name
                    return full_name
        elif sender_id < 0:
            groups = await vk_user.api.groups.get_by_id(group_ids=[abs(sender_id)])
            if groups:
                g_name = getattr(groups[0], "name", "") or ""
                if g_name:
                    NAME_CACHE[sender_id] = g_name
                    return g_name
    except Exception as exc:
        logger.warning("Не удалось получить имя отправителя VK %s: %s", sender_id, exc)

    fallback = f"Пользователь {sender_id}"
    NAME_CACHE[sender_id] = fallback
    return fallback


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


# ---------------------------------------------------------------------------
# Извлечение и форматирование контента VK
# ---------------------------------------------------------------------------
def get_best_vk_photo_url(photo_obj: Any) -> str | None:
    """Возвращает ссылку на фотографию максимального разрешения из объекта Photo."""
    orig = getattr(photo_obj, "orig_photo", None)
    if orig and getattr(orig, "url", None):
        return orig.url

    sizes = getattr(photo_obj, "sizes", None) or []
    if not sizes:
        return None

    best = max(
        sizes,
        key=lambda s: (getattr(s, "width", 0) or 0) * (getattr(s, "height", 0) or 0),
    )
    return getattr(best, "url", None)


def get_best_vk_video_url(video_obj: Any) -> str | None:
    """Пытается достать прямую ссылку на MP4 из объекта Video (если доступно)."""
    files = getattr(video_obj, "files", None)
    if not files:
        return None

    if hasattr(files, "model_dump"):
        data = files.model_dump(exclude_none=True)
    elif isinstance(files, dict):
        data = files
    else:
        data = getattr(files, "__dict__", {})

    for key in ("mp4_1080", "mp4_720", "mp4_480", "mp4_360", "mp4_240"):
        val = data.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
    return None


def format_vk_poll_html(poll_obj: Any) -> str:
    """Форматирует опрос VK в HTML по единому шаблону проекта."""
    question = (getattr(poll_obj, "question", "") or "").strip()
    answers = getattr(poll_obj, "answers", None) or []

    lines = ["<i>[Опрос]</i>"]
    if question:
        lines.append(f"\n<i><u>{html.escape(question)}</u></i>")

    opt_lines: list[str] = []
    for ans in answers:
        ans_text = (getattr(ans, "text", "") or "").strip()
        if ans_text:
            opt_lines.append(f"<i>- {html.escape(ans_text)}</i>")

    if opt_lines:
        lines.append("\n" + "\n".join(opt_lines))

    return "\n".join(lines)


async def format_vk_action_stub(action: Any) -> str:
    """Форматирует системное событие беседы VK (исключение, вход, смена названия)."""
    raw_type = getattr(action, "type", "")
    if hasattr(raw_type, "value"):
        raw_type = raw_type.value
    act_type = str(raw_type).strip().lower()

    member_id = getattr(action, "member_id", None)
    target_name = await resolve_sender_name(member_id) if member_id else ""
    new_title = (getattr(action, "text", "") or "").strip()

    if act_type == "chat_kick_user":
        return f"[Исключил(а) из беседы: {target_name}]" if target_name else "[Вышел(ла) из беседы]"
    if act_type == "chat_invite_user":
        return f"[Добавил(а) в беседу: {target_name}]" if target_name else "[Добавление в беседу]"
    if act_type == "chat_invite_user_by_link":
        return "[Присоединился(ась) по ссылке]"
    if act_type == "chat_title_update":
        return (
            f"[Название беседы изменено на «{new_title}»]"
            if new_title
            else "[Изменено название беседы]"
        )
    if act_type == "chat_photo_update":
        return "[Обновлено фото беседы]"
    if act_type == "chat_photo_remove":
        return "[Удалено фото беседы]"
    if act_type == "chat_pin_message":
        return "[Закреплено сообщение]"
    if act_type == "chat_unpin_message":
        return "[Откреплено сообщение]"

    return "[Системное уведомление беседы]"


def collect_vk_payload(
    msg_obj: Any,
    text_parts: list[str],
    attaches_out: list[Any],
    depth: int = 0,
) -> None:
    """Рекурсивно собирает текст и вложения из сообщения и вложенных fwd_messages."""
    if msg_obj is None or depth > 5:
        return

    msg_text = (getattr(msg_obj, "text", None) or "").strip()
    if msg_text:
        text_parts.append(msg_text)

    attaches = getattr(msg_obj, "attachments", None) or []
    attaches_out.extend(attaches)

    fwd_list = getattr(msg_obj, "fwd_messages", None) or []
    for fwd in fwd_list:
        collect_vk_payload(fwd, text_parts, attaches_out, depth=depth + 1)


# ---------------------------------------------------------------------------
# Обработчик входящих сообщений VK (СТРОГО ТОЛЬКО ЧТЕНИЕ!)
# ---------------------------------------------------------------------------
@vk_user.on.message()
async def on_vk_message(message: Message) -> None:
    peer_id = getattr(message, "peer_id", None)
    if peer_id is None or peer_id not in VK_ROUTES:
        return

    # Игнорируем собственные исходящие сообщения
    if getattr(message, "out", 0) == 1:
        return
    if SELF_VK_ID is not None and getattr(message, "from_id", None) == SELF_VK_ID:
        return

    msg_id = getattr(message, "id", None)
    if is_duplicate_message(peer_id, msg_id):
        return

    topic_id = VK_ROUTES[peer_id]
    sender_name = await resolve_sender_name(getattr(message, "from_id", None))
    safe_sender = html.escape(sender_name)

    is_forwarded = bool(getattr(message, "fwd_messages", None))
    collected_texts: list[str] = []
    collected_attaches: list[Any] = []
    collect_vk_payload(message, collected_texts, collected_attaches)

    italic_markers: list[str] = []
    raw_html_blocks: list[str] = []
    extra_links: list[str] = []
    download_queue: list[tuple[str, str, str]] = []  # (url, filename, media_kind)
    oversize_detected = False

    # Системное действие чата (исключение, вход, переименование)
    action = getattr(message, "action", None)
    if action is not None:
        italic_markers.append(await format_vk_action_stub(action))

    # Разбираем вложения VK
    for idx, att in enumerate(collected_attaches, start=1):
        raw_type = getattr(att, "type", "")
        if hasattr(raw_type, "value"):
            raw_type = raw_type.value
        att_type = str(raw_type).strip().lower()

        if att_type == "photo" and getattr(att, "photo", None):
            photo = att.photo
            url = get_best_vk_photo_url(photo)
            if url:
                p_id = getattr(photo, "id", idx)
                download_queue.append((url, f"vk_photo_{p_id}.jpg", "photo"))

        elif att_type == "doc" and getattr(att, "doc", None):
            doc = att.doc
            size = int(getattr(doc, "size", 0) or 0)
            if size > MAX_FILE_SIZE_BYTES:
                oversize_detected = True
                continue
            url = getattr(doc, "url", None)
            if url:
                title = (getattr(doc, "title", "") or f"doc_{idx}").strip()
                ext = (getattr(doc, "ext", "") or "").strip().lstrip(".")
                if ext and not title.lower().endswith(f".{ext.lower()}"):
                    title = f"{title}.{ext}"
                download_queue.append((url, title, "document"))

        elif att_type == "video" and getattr(att, "video", None):
            video = att.video
            v_owner = getattr(video, "owner_id", 0)
            v_id = getattr(video, "id", idx)
            v_title = (getattr(video, "title", "") or "Видео").strip()
            mp4_url = get_best_vk_video_url(video)
            if mp4_url:
                download_queue.append((mp4_url, f"vk_video_{v_id}.mp4", "video"))
            else:
                italic_markers.append(f"[Видео: {v_title}]")
                extra_links.append(f"https://vk.com/video{v_owner}_{v_id}")

        elif att_type == "audio_message" and getattr(att, "audio_message", None):
            aud_msg = att.audio_message
            url = getattr(aud_msg, "link_ogg", None) or getattr(aud_msg, "link_mp3", None)
            if url:
                a_id = getattr(aud_msg, "id", idx)
                download_queue.append((url, f"vk_voice_{a_id}.ogg", "voice"))

        elif att_type == "audio" and getattr(att, "audio", None):
            aud = att.audio
            artist = (getattr(aud, "artist", "") or "").strip()
            title = (getattr(aud, "title", "") or "").strip()
            track = " — ".join(p for p in (artist, title) if p) or "Аудиозапись"
            italic_markers.append(f"[Аудио: {track}]")

        elif att_type == "sticker":
            italic_markers.append("[Стикер]")

        elif att_type == "poll" and getattr(att, "poll", None):
            raw_html_blocks.append(format_vk_poll_html(att.poll))

        elif att_type == "wall" and getattr(att, "wall", None):
            wall = att.wall
            w_owner = getattr(wall, "owner_id", 0)
            w_id = getattr(wall, "id", 0)
            w_text = (getattr(wall, "text", "") or "").strip()
            italic_markers.append("[Запись со стены]")
            if w_text:
                collected_texts.append(w_text)
            extra_links.append(f"https://vk.com/wall{w_owner}_{w_id}")
            for w_att in getattr(wall, "attachments", None) or []:
                if getattr(w_att, "photo", None):
                    p_url = get_best_vk_photo_url(w_att.photo)
                    if p_url:
                        download_queue.append((p_url, f"wall_photo_{w_id}.jpg", "photo"))

        elif att_type == "link" and getattr(att, "link", None):
            lnk_url = (getattr(att.link, "url", "") or "").strip()
            if lnk_url and not any(lnk_url in t for t in collected_texts):
                extra_links.append(lnk_url)

        else:
            italic_markers.append(f"[Вложение VK: {att_type or 'неизвестный тип'}]")

    # --- Сборка итогового текста ---
    all_raw_texts = collected_texts + extra_links
    raw_text_combined = "\n\n".join(all_raw_texts)

    body_parts: list[str] = []
    if raw_text_combined:
        body_parts.append(html.escape(raw_text_combined))
    for marker in italic_markers:
        body_parts.append(f"<i>{html.escape(marker)}</i>")
    for block in raw_html_blocks:
        body_parts.append(block)

    if is_forwarded:
        header = f"<b>{safe_sender}</b>\n<i>пересланное сообщение</i>"
    else:
        header = f"<b>{safe_sender}</b>"

    base_body = f"{header}\n" + "\n".join(body_parts) if body_parts else header

    # Случай А: нет файлов для скачивания
    if not download_queue:
        if oversize_detected:
            stub_html = f"<i>{html.escape(OVERSIZE_STUB)}</i>"
            base_body = f"{base_body}\n\n{stub_html}"
        elif not body_parts:
            return

        try:
            await send_text_to_topic(topic_id, base_body, raw_text_for_preview=raw_text_combined)
            logger.info(
                "Переслано сообщение из VK %s в тему TG %s от %s",
                peer_id,
                topic_id,
                sender_name,
            )
        except Exception as exc:
            logger.error("Ошибка отправки текста из VK в Telegram: %s", exc)
        return

    # Случай Б: есть медиафайлы для скачивания и группировки
    sent_media_count = 0
    caption_used = False

    if len(base_body) > TG_CAPTION_LIMIT:
        try:
            await send_text_to_topic(topic_id, base_body, raw_text_for_preview=raw_text_combined)
            caption_used = True
        except Exception as exc:
            logger.error("Ошибка отправки длинной подписи из VK в Telegram: %s", exc)

    with tempfile.TemporaryDirectory(prefix="vk_bridge_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        downloaded_items: list[tuple[Path, str]] = []

        async with aiohttp.ClientSession() as http_session:
            for idx, (url, fname, m_kind) in enumerate(download_queue, start=1):
                try:
                    safe_name = Path(fname).name
                    local_file = tmp_path / f"{idx}_{safe_name}"
                    await download_url_to_file(http_session, url, local_file)
                    downloaded_items.append((local_file, m_kind))
                except FileTooLargeError:
                    oversize_detected = True
                    logger.warning(
                        "Вложение #%d из VK %s превышает лимит 50 МБ — пропущено.",
                        idx,
                        peer_id,
                    )
                except Exception as exc:
                    logger.error(
                        "Сбой при скачивании вложения #%d из VK %s: %s",
                        idx,
                        peer_id,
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
                    "Переслано вложений (%d шт.) из VK %s в тему TG %s от %s",
                    len(group),
                    peer_id,
                    topic_id,
                    sender_name,
                )
            except (TelegramEntityTooLarge, TelegramBadRequest) as exc:
                if "too big" in str(exc).lower() or "entity too large" in str(exc).lower():
                    oversize_detected = True
                    logger.warning("Telegram отклонил большой файл из VK: %s", exc)
                else:
                    logger.error("Ошибка Telegram API при отправке группы медиа из VK: %s", exc)
            except Exception as exc:
                logger.error("Ошибка отправки альбома из VK в Telegram: %s", exc)

        for v_path, v_kind in voice_items:
            try:
                caption = base_body if not caption_used else None
                await send_media_to_topic(topic_id, v_path, v_kind, caption=caption)
                caption_used = True
                sent_media_count += 1
                logger.info(
                    "Переслано голосовое из VK %s в тему TG %s от %s",
                    peer_id,
                    topic_id,
                    sender_name,
                )
            except Exception as exc:
                logger.error("Ошибка отправки голосового из VK в Telegram: %s", exc)

    if oversize_detected:
        stub_html = f"<i>{html.escape(OVERSIZE_STUB)}</i>"
        final_text = f"{base_body}\n\n{stub_html}" if not caption_used else stub_html
        try:
            await send_text_to_topic(topic_id, final_text, raw_text_for_preview=raw_text_combined)
        except Exception as exc:
            logger.error("Ошибка отправки заглушки о превышении размера: %s", exc)
    elif sent_media_count == 0 and not caption_used:
        try:
            await send_text_to_topic(
                topic_id,
                f"{base_body}\n\n<i>[Не удалось загрузить вложение из VK]</i>",
                raw_text_for_preview=raw_text_combined,
            )
        except Exception as exc:
            logger.error("Ошибка отправки резервного текста из VK в Telegram: %s", exc)


# ---------------------------------------------------------------------------
# Инициализация при старте и точка входа
# ---------------------------------------------------------------------------
async def init_vk_session() -> None:
    global SELF_VK_ID

    me_list = await vk_user.api.users.get()
    if me_list:
        SELF_VK_ID = me_list[0].id
        first = getattr(me_list[0], "first_name", "") or ""
        last = getattr(me_list[0], "last_name", "") or ""
        NAME_CACHE[SELF_VK_ID] = f"{first} {last}".strip()

    logger.info("Успешный вход в VK! Ваш User ID: %s", SELF_VK_ID)
    logger.info("Подключение к VK: прямое (без прокси)")
    logger.info("Прокси Telegram: %s", TG_PROXY_URL or "отключен (напрямую)")
    logger.info("Активных маршрутов (VK -> TG Topic): %d", len(VK_ROUTES))
    for p_id, t_id in VK_ROUTES.items():
        logger.info("  Маршрут: VK peer_id=%s -> TG topic_id=%s", p_id, t_id)

    if not VK_ROUTES:
        logger.warning(
            "ВНИМАНИЕ: Заполните VK_CHAT_1_ID и TG_VK_TOPIC_1_ID в .env после выбора беседы ниже!"
        )

    # Выводим список групповых бесед для удобного копирования peer_id в .env
    try:
        convs = await vk_user.api.messages.get_conversations(count=50, filter="all")
        logger.info("=== Список доступных групповых бесед в VK ===")
        for item in getattr(convs, "items", None) or []:
            conv = getattr(item, "conversation", None)
            peer = getattr(conv, "peer", None)
            p_id = getattr(peer, "id", None)
            if p_id and p_id >= VK_PEER_OFFSET:
                chat_settings = getattr(conv, "chat_settings", None)
                title = getattr(chat_settings, "title", None) or "(беседа без названия)"
                logger.info("  peer_id: %s | Название: %s", p_id, title)
        logger.info("=============================================")
    except Exception as exc:
        logger.error("Ошибка при получении списка бесед VK: %s", exc)


async def main() -> None:
    logger.info("Запуск моста VK -> Telegram (режим строгого чтения в VK)...")
    try:
        await init_vk_session()
        await vk_user.run_polling()
    except VKAPIError[5] as exc:
        logger.critical(
            "КРИТИЧЕСКАЯ ОШИБКА АВТОРИЗАЦИИ VK (код 5): токен недействителен или отозван! %s",
            exc,
        )
        sys.exit(2)
    finally:
        await tg_bot.session.close()
        logger.info("Сессия Telegram-бота закрыта.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановка скрипта VK пользователем.")