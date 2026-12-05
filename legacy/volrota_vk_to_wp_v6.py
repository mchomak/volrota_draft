#!/usr/bin/env python3
# VK -> WordPress: получает одну публикацию VK, загружает медиа и сохраняет запись только как черновик.
# Публикация через #publish никогда не выполняется.

from __future__ import annotations

import argparse
from datetime import datetime
from html import escape
import json
import mimetypes
from pathlib import Path
import re
import sys
import time
import traceback
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout


BASE = Path(__file__).resolve().parent.parent
SITE = "https://volrota.ru"
DEFAULT_CATEGORY = "Новости Движения"
MAX_IMAGE_BYTES = 30 * 1024 * 1024

MONTHS = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4,
    "май": 5, "мая": 5, "июн": 6, "июл": 7,
    "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
}
MONTH_PATTERN = (
    r"янв[а-яё]*|фев[а-яё]*|мар[а-яё]*|апр[а-яё]*|"
    r"май|мая|июн[а-яё]*|июл[а-яё]*|авг[а-яё]*|"
    r"сен[а-яё]*|окт[а-яё]*|ноя[а-яё]*|дек[а-яё]*"
)
DATE_RE = re.compile(
    rf"(?P<day>\d{{1,2}})\s+(?P<month>{MONTH_PATTERN})\s+"
    r"(?P<year>\d{4})(?:\s*г(?:ода)?\.?)?"
    r"(?:\s*[,;]?\s*(?P<hour>\d{1,2}):(?P<minute>\d{2}))?",
    re.IGNORECASE,
)
HASHTAG_RE = re.compile(r"#[\w]+", re.UNICODE)
MEDIA_RE = re.compile(r"\b(?P<type>video|photo)(?P<owner>-?\d+)_(?P<id>\d+)\b", re.I)
DIRECT_MEDIA_ID_RE = re.compile(r"(-?\d+)_(\d+)")
EXPAND_RE = re.compile(r"показать\s+(?:полностью|ещ[её]|далее)", re.I)
MEDIA_URL_RE = re.compile(r"\.(?:mp4|m3u8|m4s|ts|mpd)(?:$|[?#])", re.I)
GREETING_RE = re.compile(
    r"^\s*(?:поздравляем\b|поздравление\b|с\s+(?:дн[её]м|праздником|юбилеем)\b)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# VK parser
# ---------------------------------------------------------------------------

def parse_post_id(url: str) -> str:
    parsed = urlparse(url)
    match = re.search(r"/wall(-?\d+_\d+)(?:$|[/?#])", parsed.path)
    if not match:
        query_post = parse_qs(parsed.query).get("w", [""])[0]
        match = re.fullmatch(r"wall(-?\d+_\d+)", query_post)
    if not match:
        raise ValueError("Ссылка должна вести на публикацию VK вида /wall-123_456.")
    return match.group(1)


def clean_text(raw: str) -> str:
    lines = [line.strip() for line in (raw or "").replace("\xa0", " ").splitlines()]
    result = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", result)


def extract_title(raw: str) -> str | None:
    return next((line.strip() for line in (raw or "").splitlines() if line.strip()), None)


def normalize_datetime(value: str) -> str | None:
    normalized = (value or "").replace("\xa0", " ").replace("ё", "е")
    match = DATE_RE.search(normalized)
    if not match or not match.group("hour"):
        return None
    month = MONTHS.get(match.group("month").lower()[:3])
    if not month:
        return None
    try:
        return datetime(
            int(match.group("year")),
            month,
            int(match.group("day")),
            int(match.group("hour")),
            int(match.group("minute")),
        ).isoformat(timespec="seconds")
    except ValueError:
        return None


def extract_media_ids(attribute_sets: list[dict[str, str]]) -> list[dict[str, Any]]:
    media: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    for attrs in attribute_sets:
        candidates: list[tuple[str, int, int]] = []
        for name, value in attrs.items():
            kind = {"data-video": "video", "data-photo": "photo"}.get(name.lower())
            direct = DIRECT_MEDIA_ID_RE.fullmatch(value or "") if kind else None
            if direct:
                candidates.append((kind, int(direct.group(1)), int(direct.group(2))))
            for match in MEDIA_RE.finditer(value or ""):
                candidates.append((
                    match.group("type").lower(),
                    int(match.group("owner")),
                    int(match.group("id")),
                ))
        for item in candidates:
            if item in seen:
                continue
            seen.add(item)
            media.append({
                "type": item[0],
                "owner_id": item[1],
                "media_id": item[2],
                "order": len(media) + 1,
            })
    return media


def block_media_request(route: Any) -> None:
    """Блокирует видеоплеер и видеопотоки, но не изображения и DOM публикации."""
    request = route.request
    url = request.url.lower()
    is_video_player = "video_ext.php" in url
    is_media_payload = request.resource_type == "media" or bool(MEDIA_URL_RE.search(url))
    if is_video_player or is_media_payload:
        route.abort()
    else:
        route.continue_()


def is_visible(element: Any) -> bool:
    try:
        return element.is_visible()
    except Exception:
        return False


def expand_post_text(post: Any, page: Any) -> bool:
    expanded = False
    controls = post.locator("button, [role='button'], a")
    for index in range(min(controls.count(), 80)):
        control = controls.nth(index)
        if not is_visible(control):
            continue
        try:
            label = clean_text(control.inner_text(timeout=1000))
            aria = control.get_attribute("aria-label") or ""
            if EXPAND_RE.search(f"{label} {aria}"):
                control.click(timeout=2500)
                page.wait_for_timeout(350)
                expanded = True
        except Exception:
            continue
    return expanded


def collect_post_text(post: Any) -> tuple[str, dict[str, Any]]:
    selectors = (
        '[data-testid="showmoretext"]',
        '[data-testid="post-text"]',
        ".wall_post_text",
    )
    found: list[str] = []
    counts: dict[str, int] = {}
    for selector in selectors:
        locator = post.locator(selector)
        counts[selector] = locator.count()
        for index in range(min(locator.count(), 10)):
            node = locator.nth(index)
            if is_visible(node):
                try:
                    value = clean_text(node.inner_text(timeout=2000))
                    if value:
                        found.append(value)
                except Exception:
                    pass
    unique = list(dict.fromkeys(found))
    text = max(unique, key=len) if unique else ""
    return text, {
        "text_selector_counts": counts,
        "visible_text_blocks": len(found),
        "text_characters": len(text),
    }


def collect_date_candidates(page: Any, post: Any, post_id: str) -> tuple[list[str], list[dict[str, str]]]:
    details: list[dict[str, str]] = []
    links = post.locator('a[data-testid="post_date_block_preview"]')
    if links.count() == 0:
        links = post.locator("a[href*='wall']")

    selected = None
    for index in range(min(links.count(), 20)):
        link = links.nth(index)
        href = link.get_attribute("href") or ""
        if f"wall{post_id}" in href:
            selected = link
            break
    if selected is None and links.count():
        selected = links.first

    if selected is not None:
        try:
            selected.scroll_into_view_if_needed(timeout=3000)
            selected.hover(timeout=4000)
            page.wait_for_timeout(900)
        except Exception:
            pass
        try:
            values = selected.evaluate(
                """a => {
                    const out = [];
                    const add = (source, value) => {
                        if (value && String(value).trim()) out.push({source, text: String(value).trim()});
                    };
                    add('anchor.innerText', a.innerText);
                    add('anchor.title', a.title);
                    add('anchor.aria-label', a.getAttribute('aria-label'));
                    add('anchor.data-tooltip', a.getAttribute('data-tooltip'));
                    add('anchor.data-tooltip-content', a.getAttribute('data-tooltip-content'));
                    add('anchor.data-original-title', a.getAttribute('data-original-title'));
                    for (const id of (a.getAttribute('aria-describedby') || '').split(/\\s+/)) {
                        if (id) add('aria-describedby:' + id, document.getElementById(id)?.innerText || '');
                    }
                    return out;
                }"""
            )
            details.extend({"source": item["source"], "text": item["text"]} for item in values)
        except Exception:
            pass

    try:
        values = page.evaluate(
            """() => {
                const selectors = [
                    '[role="tooltip"]',
                    '[data-testid*="tooltip" i]',
                    '[class*="tooltip" i]',
                    '[class*="Tooltip"]',
                    '[data-radix-popper-content-wrapper]',
                    '[data-state="open"]'
                ];
                const nodes = [...new Set(selectors.flatMap(s => [...document.querySelectorAll(s)]))];
                const out = [];
                for (const el of nodes) {
                    const style = getComputedStyle(el);
                    if (!el.getClientRects().length || style.visibility === 'hidden' || style.display === 'none') continue;
                    const text = (el.innerText || el.textContent || '').trim();
                    if (text) out.push({source: 'visible-tooltip:' + el.tagName.toLowerCase(), text: text.slice(0, 500)});
                }
                return out;
            }"""
        )
        details.extend({"source": item["source"], "text": item["text"]} for item in values)
    except Exception:
        pass

    seen: set[tuple[str, str]] = set()
    clean_details: list[dict[str, str]] = []
    for item in details:
        key = (item["source"], item["text"])
        if key not in seen:
            seen.add(key)
            clean_details.append(item)
    return list(dict.fromkeys(item["text"] for item in clean_details)), clean_details


def collect_dom_media(post: Any) -> dict[str, Any]:
    return post.evaluate(
        """root => {
            const attrsOf = el => Object.fromEntries([...el.attributes].map(a => [a.name, a.value]));
            const urlsOf = img => {
                const values = [];
                const add = (url, width = 0) => {
                    if (url && /^https?:\\/\\//i.test(url)) values.push({url, width});
                };
                add(img.currentSrc || '');
                add(img.getAttribute('src') || '');
                add(img.getAttribute('data-src') || '');
                add(img.getAttribute('data-original') || '');
                add(img.getAttribute('data-lazy-src') || '');
                const srcset = img.getAttribute('srcset') || img.getAttribute('data-srcset') || '';
                for (const part of srcset.split(',')) {
                    const bits = part.trim().split(/\\s+/);
                    if (bits[0]) {
                        const descriptor = bits[1] || '';
                        const width = parseInt(descriptor, 10) || (descriptor.endsWith('x') ? Math.round(parseFloat(descriptor) * 1000) : 0);
                        add(bits[0], width);
                    }
                }
                const seen = new Set();
                return values.filter(v => {
                    if (seen.has(v.url)) return false;
                    seen.add(v.url);
                    return true;
                }).sort((a,b) => b.width - a.width);
            };
            const attributes = [...root.querySelectorAll('*')].map(attrsOf);
            const photoNodes = [...root.querySelectorAll('[data-photo]')].map(node => {
                const imgs = node.matches('img') ? [node] : [...node.querySelectorAll('img')];
                return {value: node.getAttribute('data-photo') || '', image_candidates: imgs.flatMap(urlsOf)};
            });
            const imageCandidates = [...root.querySelectorAll('img')].map(img => {
                const ancestors = [];
                let node = img;
                for (let i = 0; node && node !== root && i < 6; i++, node = node.parentElement) {
                    ancestors.push(attrsOf(node));
                }
                const anchor = img.closest('a');
                return {
                    alt: img.getAttribute('alt') || '',
                    width: img.naturalWidth || 0,
                    height: img.naturalHeight || 0,
                    href: anchor ? anchor.href : '',
                    urls: urlsOf(img),
                    ancestor_attributes: ancestors
                };
            });
            return {attributes, photo_nodes: photoNodes, image_candidates: imageCandidates};
        }"""
    )


def photo_key_from_attribute(name: str, value: str) -> tuple[int, int] | None:
    if name.lower() == "data-photo":
        match = DIRECT_MEDIA_ID_RE.fullmatch(value or "")
        if match:
            return int(match.group(1)), int(match.group(2))
    for match in MEDIA_RE.finditer(value or ""):
        if match.group("type").lower() == "photo":
            return int(match.group("owner")), int(match.group("id"))
    return None


def attach_photo_urls(media: list[dict[str, Any]], dom_media: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    photos = [dict(item) for item in media if item["type"] == "photo"]
    by_key: dict[tuple[int, int], list[dict[str, Any]]] = {}

    def add_urls(key: tuple[int, int] | None, candidates: list[dict[str, Any]]) -> None:
        if key is None:
            return
        bucket = by_key.setdefault(key, [])
        known = {item["url"] for item in bucket}
        for candidate in candidates:
            url = candidate.get("url", "")
            if url.startswith(("http://", "https://")) and url not in known:
                bucket.append({"url": url, "width": int(candidate.get("width") or 0)})
                known.add(url)

    for node in dom_media.get("photo_nodes", []):
        key = photo_key_from_attribute("data-photo", node.get("value", ""))
        add_urls(key, node.get("image_candidates", []))

    for image in dom_media.get("image_candidates", []):
        keys: set[tuple[int, int]] = set()
        for attrs in image.get("ancestor_attributes", []):
            for name, value in attrs.items():
                key = photo_key_from_attribute(name, value)
                if key:
                    keys.add(key)
        for key in keys:
            add_urls(key, image.get("urls", []))

    for photo in photos:
        key = (photo["owner_id"], photo["media_id"])
        candidates = sorted(by_key.get(key, []), key=lambda item: item.get("width", 0), reverse=True)
        photo["image_urls"] = candidates
        photo["download_status"] = "pending" if candidates else "url_not_found"
        photo["downloaded_file"] = None

    diagnostics = {
        "photo_dom_nodes": len(dom_media.get("photo_nodes", [])),
        "image_elements_in_post": len(dom_media.get("image_candidates", [])),
        "photos_with_image_urls": sum(bool(item["image_urls"]) for item in photos),
    }
    return photos, diagnostics


def image_extension(content_type: str, body: bytes, url: str) -> str | None:
    if body.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if body[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if body.startswith(b"RIFF") and body[8:12] == b"WEBP":
        return ".webp"
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime.startswith("image/"):
        return mimetypes.guess_extension(mime) or ".img"
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"} else None


def download_photo_files(context: Any, photos: list[dict[str, Any]], media_dir: Path) -> dict[str, Any]:
    media_dir.mkdir(parents=True, exist_ok=True)
    downloaded = failed = 0
    for photo in photos:
        candidates = photo.get("image_urls", [])
        if not candidates:
            photo["download_status"] = "url_not_found"
            failed += 1
            continue
        last_error = "Не удалось скачать изображение."
        saved = False
        for candidate in candidates:
            url = candidate["url"]
            try:
                response = context.request.get(
                    url, timeout=30000, headers={"Referer": "https://vk.ru/"}
                )
                if not response.ok:
                    last_error = f"HTTP {response.status}"
                    continue
                body = response.body()
                if not body:
                    last_error = "Пустой ответ изображения."
                    continue
                if len(body) > MAX_IMAGE_BYTES:
                    last_error = "Файл превышает лимит 30 МБ."
                    continue
                extension = image_extension(response.headers.get("content-type", ""), body, url)
                if not extension:
                    last_error = "Ответ не распознан как изображение."
                    continue
                filename = f"photo_{int(photo['order']):02d}_{photo['media_id']}{extension}"
                destination = media_dir / filename
                destination.write_bytes(body)
                photo["downloaded_file"] = str(destination)
                photo["download_status"] = "downloaded"
                photo["downloaded_bytes"] = len(body)
                downloaded += 1
                saved = True
                break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
        if not saved:
            photo["download_status"] = "failed"
            photo["download_error"] = last_error
            failed += 1
    return {
        "downloaded": downloaded,
        "failed_or_unavailable": failed,
        "directory": str(media_dir),
    }


def build_video_embed(video: dict[str, Any]) -> dict[str, Any]:
    owner = int(video["owner_id"])
    media_id = int(video["media_id"])
    url = f"https://vk.com/video_ext.php?oid={owner}&id={media_id}&autoplay=0"
    return {
        **video,
        "embed_url_candidate": url,
        "embed_html_candidate": (
            f'<iframe src="{escape(url, quote=True)}" width="853" height="480" '
            'frameborder="0" allow="encrypted-media; fullscreen; picture-in-picture" '
            'allowfullscreen></iframe>'
        ),
        "embed_verified": False,
    }


def snapshot_post(page: Any, post_url: str, post_id: str) -> dict[str, Any]:
    post = page.locator(f'[data-testid="post"][data-post-id="{post_id}"]')
    count = post.count()
    if count != 1:
        raise RuntimeError(f"Контейнер публикации не найден однозначно: найдено {count}.")
    post.wait_for(state="visible", timeout=25000)

    expanded = expand_post_text(post, page)
    raw_text, text_diag = collect_post_text(post)
    date_candidates, date_details = collect_date_candidates(page, post, post_id)
    published_at = next(
        (value for candidate in date_candidates if (value := normalize_datetime(candidate))),
        None,
    )
    if not raw_text:
        raise RuntimeError("Не удалось извлечь текст публикации.")
    if not published_at:
        raise RuntimeError(
            "Не удалось извлечь точную дату. Tooltip не найден; черновик не создаётся."
        )

    title = extract_title(raw_text)
    if not title:
        raise RuntimeError("Не удалось определить заголовок публикации.")
    body = "\n".join(raw_text.splitlines()[1:]).strip()

    # Хештеги из отдельных DOM-элементов, fallback — из текста.
    hashtags = [
        node.inner_text().strip()
        for node in post.locator('[data-testid="post-text-hashtag"]').all()
        if is_visible(node)
    ]
    if not hashtags:
        hashtags = HASHTAG_RE.findall(body)
    hashtags = list(dict.fromkeys(tag.strip() for tag in hashtags if tag.strip()))

    # Убираем отдельные строки из одних хештегов из тела: они попадут в поле «Метки».
    body_lines = [
        line for line in body.splitlines()
        if not re.fullmatch(r"(?:\s*#[\w]+\s*)+", line.strip())
    ]
    body = "\n".join(body_lines).strip()

    dom_media = collect_dom_media(post)
    media = extract_media_ids(dom_media.get("attributes", []))
    photos, photo_diag = attach_photo_urls(media, dom_media)
    videos = [build_video_embed(item) for item in media if item["type"] == "video"]

    repost_selectors = (
        '[data-testid*="repost" i]',
        '[data-testid*="copy_quote" i]',
        '.copy_quote',
        '.copy_post',
        '.wall_post_copy',
    )
    is_repost = any(post.locator(selector).count() > 0 for selector in repost_selectors)

    return {
        "source": post_url,
        "post_id": post_id,
        "published_at": published_at,
        "timezone": None,
        "title": title,
        "text": body,
        "hashtags": hashtags,
        "photos": photos,
        "videos": videos,
        "is_repost": is_repost,
        "diagnostics": {
            **text_diag,
            **photo_diag,
            "date_candidate_details": date_details,
            "text_expansion_clicked": expanded,
            "media_ids_found": len(media),
        },
    }


def should_skip_post(data: dict[str, Any], force: bool = False) -> list[str]:
    reasons: list[str] = []
    if data.get("is_repost"):
        reasons.append("похоже на репост")
    if GREETING_RE.search(data.get("title", "")):
        reasons.append("похоже на поздравительную публикацию")
    if data.get("photos") and not data.get("videos") and len(data.get("text", "").strip()) < 80:
        reasons.append("похоже на публикацию-картинку без полноценного текста")
    return [] if force else reasons


# ---------------------------------------------------------------------------
# WordPress Classic Editor automation
# ---------------------------------------------------------------------------

def require_admin(page: Any) -> None:
    url = urlparse(page.url)
    if (
        url.scheme != "https"
        or url.hostname != "volrota.ru"
        or not (url.path == "/wp-admin" or url.path.startswith("/wp-admin/"))
    ):
        raise RuntimeError("Не открыт wp-admin на volrota.ru.")


def find_admin_page(context: Any) -> Any | None:
    for candidate in reversed(context.pages):
        if candidate.is_closed():
            continue
        try:
            require_admin(candidate)
            if candidate.locator("#wpadminbar").count() == 1:
                return candidate
        except Exception:
            continue
    return None


def one_visible(page: Any, selector: str) -> Any:
    locator = page.locator(selector)
    visible = [
        locator.nth(index)
        for index in range(locator.count())
        if locator.nth(index).is_visible()
    ]
    if len(visible) != 1:
        raise RuntimeError(
            f"Ожидался один видимый элемент {selector}, найдено {len(visible)}."
        )
    return visible[0]


def wait_for_wordpress_authorization(context: Any, page: Any) -> Any | None:
    page.goto(SITE + "/wp-admin/edit.php", wait_until="domcontentloaded", timeout=90000)
    print("\nОткрыт WordPress: https://volrota.ru/wp-admin")
    print("Если требуется, войдите в аккаунт redaktor в открывшемся браузере.")
    print("После появления списка записей нажмите Enter в терминале.")
    print("Для отмены введите НЕТ. Пароль в чат не отправляйте.")

    while True:
        answer = input("После авторизации нажмите Enter: ").strip().upper()
        if answer in {"НЕТ", "NO", "N"}:
            return None

        selected = find_admin_page(context)
        if selected is None:
            page = context.new_page() if page.is_closed() else page
            page.goto(SITE + "/wp-admin/edit.php", wait_until="domcontentloaded", timeout=90000)
            selected = find_admin_page(context)

        if selected is not None:
            selected.set_default_timeout(15000)
            selected.bring_to_front()
            print("Авторизованная панель WordPress подтверждена.")
            return selected

        print("Авторизация пока не подтверждена. Войдите в WordPress и нажмите Enter ещё раз.")


def switch_to_text_mode(page: Any) -> Any:
    textarea = page.locator("textarea#content")
    if not textarea.is_visible():
        one_visible(page, "#content-html").click()
        textarea.wait_for(state="visible", timeout=10000)
    return one_visible(page, "textarea#content")


def switch_to_visual_mode(page: Any) -> None:
    visual = page.locator("#content-tmce")
    if visual.count() == 1 and visual.is_visible():
        visual.click()
        page.wait_for_timeout(1200)


def choose_gallery_columns(photo_count: int) -> int:
    if photo_count <= 1:
        return 1
    if photo_count <= 4:
        return 2
    if photo_count <= 9:
        return 3
    return 4


def attachment_rows(page: Any, modal: Any | None = None) -> list[dict[str, Any]]:
    """Считывает вложения только из активного media modal, если он передан."""
    selector = "li.attachment[data-id]"
    root = modal if modal is not None else page.locator("body")
    return root.locator(selector).evaluate_all(
        """nodes => nodes.map(li => ({
            id: li.getAttribute('data-id'),
            aria: li.getAttribute('aria-label') || '',
            checked: li.getAttribute('aria-checked'),
            className: li.className || '',
            text: (li.innerText || '').trim(),
            image: li.querySelector('img')?.getAttribute('src') || '',
            title: li.querySelector('img')?.getAttribute('alt') || ''
        }))"""
    )


def attachment_row_is_upload_ready(row: dict[str, Any]) -> bool:
    classes = set(str(row.get("className") or "").split())
    return (
        "save-ready" in classes
        and not classes.intersection({"uploading", "upload-error", "upload-failed"})
    )


def row_matches_stem(row: dict[str, Any], stem: str) -> bool:
    haystack = " ".join(
        str(row.get(key) or "")
        for key in ("aria", "text", "image", "title")
    ).lower()
    return stem.lower() in haystack


def attachment_row_is_selected(row: dict[str, Any]) -> bool:
    classes = set(str(row.get("className") or "").split())
    return row.get("checked") == "true" or "selected" in classes


def attachment_id_sort_key(row: dict[str, Any]) -> int:
    try:
        return int(str(row.get("id") or "0"))
    except (TypeError, ValueError):
        return 0


def resolve_gallery_attachment_rows(
    rows: list[dict[str, Any]],
    expected_stems: list[str],
) -> dict[str, dict[str, Any]]:
    """
    Сопоставляет файлы текущего экрана галереи с исходными именами VK.

    WordPress может показывать повторные загрузки одинаковых файлов с новыми ID.
    Поэтому нельзя переносить ID из экрана загрузки вслепую: на вкладке галереи
    выбираем актуальную save-ready запись по имени, сначала среди уже выбранных,
    а при нескольких совпадениях — с максимальным ID.
    """
    resolved: dict[str, dict[str, Any]] = {}
    for stem in expected_stems:
        candidates = [
            row for row in rows
            if row_matches_stem(row, stem) and attachment_row_is_upload_ready(row)
        ]
        if not candidates:
            continue
        selected_candidates = [
            row for row in candidates if attachment_row_is_selected(row)
        ]
        pool = selected_candidates or candidates
        resolved[stem] = max(pool, key=attachment_id_sort_key)
    return resolved


def selected_attachment_ids(rows: list[dict[str, Any]]) -> set[str]:
    return {
        str(row.get("id"))
        for row in rows
        if row.get("id") and attachment_row_is_selected(row)
    }


def wait_for_gallery_insert_button(
    page: Any,
    timeout_ms: int = 12000,
    log: Any | None = None,
) -> tuple[Any, Any] | None:
    """Ожидает фактического появления активной кнопки «Вставить галерею»."""
    deadline = time.monotonic() + timeout_ms / 1000
    last_state = None
    while time.monotonic() < deadline:
        try:
            modal = active_media_modal(page, timeout_ms=500)
            button = modal.locator("button.media-button-insert")
            if button.count() and is_visible(button):
                if log:
                    log("gallery.insert_screen_detected", button_count=button.count())
                return modal, button
            create = modal.locator("button.media-button-gallery")
            last_state = {
                "create_button_count": create.count(),
                "create_button_visible": bool(create.count() and is_visible(create)),
            }
        except Exception as exc:
            last_state = {"poll_error": f"{type(exc).__name__}: {str(exc).splitlines()[0]}"}
        page.wait_for_timeout(250)
    if log:
        log("gallery.insert_screen_wait_timeout", last_state=last_state)
    return None


def wait_for_button_enabled(button: Any, page: Any, timeout_ms: int = 30000) -> dict[str, Any]:
    """Ждёт видимую и реально активную кнопку, стабильно активную в двух опросах."""
    deadline = time.monotonic() + timeout_ms / 1000
    stable_enabled_polls = 0
    last_state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            if not is_visible(button):
                state = {"visible": False}
            else:
                state = button.evaluate(
                    """el => ({
                        visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
                        disabled: !!el.disabled,
                        ariaDisabled: el.getAttribute('aria-disabled'),
                        disabledAttribute: el.hasAttribute('disabled'),
                        className: el.className || '',
                        text: (el.innerText || '').trim(),
                        rect: (() => {
                            const r = el.getBoundingClientRect();
                            return {x:r.x, y:r.y, width:r.width, height:r.height};
                        })()
                    })"""
                )
            last_state = state
            enabled = (
                state.get("visible") is True
                and state.get("disabled") is False
                and state.get("disabledAttribute") is False
                and state.get("ariaDisabled") not in ("true", "1")
                and "disabled" not in str(state.get("className", "")).split()
            )
            stable_enabled_polls = stable_enabled_polls + 1 if enabled else 0
            if stable_enabled_polls >= 2:
                return state
        except Exception as exc:
            last_state = {"error": f"{type(exc).__name__}: {str(exc).splitlines()[0]}"}
            stable_enabled_polls = 0
        page.wait_for_timeout(400)
    raise PWTimeout(
        f"Кнопка не стала активной за {timeout_ms} мс. Последнее состояние: {last_state}"
    )


def click_create_gallery_with_retry(
    page: Any,
    expected_ids: list[str],
    attempts: int = 4,
    log: Any | None = None,
) -> tuple[Any, Any]:
    """
    Ждёт готовности всех выбранных вложений, затем нажимает «Создать новую галерею».
    На каждом повторе проверяет фактический переход на экран с кнопкой вставки.
    """
    # Не нажимаем кнопку, пока WordPress не подтвердил выбор всех ожидаемых ID.
    modal = active_media_modal(page)
    expected = set(expected_ids)
    deadline = time.monotonic() + 20000
    selection_snapshot = {}
    while time.monotonic() < deadline:
        modal = active_media_modal(page, timeout_ms=1500)
        rows = attachment_rows(page, modal)
        by_id = {str(row.get("id")): row for row in rows if row.get("id")}
        selection_snapshot = {
            attachment_id: {
                "present": attachment_id in by_id,
                "checked": by_id.get(attachment_id, {}).get("checked"),
                "className": by_id.get(attachment_id, {}).get("className", ""),
            }
            for attachment_id in expected_ids
        }
        all_present = all(item["present"] for item in selection_snapshot.values())
        all_selected = all(
            item["checked"] == "true" or "selected" in item["className"].split()
            for item in selection_snapshot.values()
        )
        if all_present and all_selected:
            break
        page.wait_for_timeout(300)
    else:
        raise PWTimeout(
            "Не подтверждено выделение всех фотографий перед созданием галереи: "
            f"{selection_snapshot}"
        )

    button = modal.locator(
        ".media-toolbar-primary.search-form button.media-button-gallery"
    )
    button.wait_for(state="visible", timeout=20000)
    ready_state = wait_for_button_enabled(button, page, timeout_ms=30000)

    selected_count = len(expected)
    if log:
        log(
            "gallery.create_button_ready",
            selected_expected=selected_count,
            selected_snapshot=selection_snapshot,
            button_state=ready_state,
        )

    strategies = ("playwright_click", "mouse_click", "keyboard_enter", "dom_click")
    last_error = None

    for attempt in range(1, attempts + 1):
        # Если переход уже произошёл, не нажимаем повторно.
        ready = wait_for_gallery_insert_button(page, timeout_ms=500, log=log)
        if ready:
            return ready

        modal = active_media_modal(page)
        button = modal.locator(
            ".media-toolbar-primary.search-form button.media-button-gallery"
        )
        button.wait_for(state="visible", timeout=20000)
        button_state = wait_for_button_enabled(button, page, timeout_ms=15000)
        if log:
            log(
                "gallery.create_click_attempt",
                attempt=attempt,
                attempts=attempts,
                strategy=strategies[min(attempt - 1, len(strategies) - 1)],
                button_state=button_state,
            )

        try:
            button.scroll_into_view_if_needed(timeout=5000)
            strategy = strategies[min(attempt - 1, len(strategies) - 1)]
            if strategy == "playwright_click":
                # Trial отделяет проблему actionability от проблемы обработчика WordPress.
                button.click(timeout=7000, trial=True)
                button.click(timeout=10000)
            elif strategy == "mouse_click":
                box = button.bounding_box()
                if not box:
                    raise RuntimeError("У кнопки нет видимой геометрии для mouse.click.")
                page.mouse.click(
                    box["x"] + box["width"] / 2,
                    box["y"] + box["height"] / 2,
                )
            elif strategy == "keyboard_enter":
                button.focus()
                page.keyboard.press("Enter")
            else:
                button.dispatch_event("click")
            if log:
                log("gallery.create_click_dispatched", attempt=attempt, strategy=strategy)
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
            if log:
                log("gallery.create_click_exception", attempt=attempt, error=last_error)

        ready = wait_for_gallery_insert_button(page, timeout_ms=10000, log=log)
        if ready:
            if log:
                log("gallery.create_transition_confirmed", attempt=attempt)
            return ready

        # Перед следующим кликом проверяем, что мы всё ещё на исходном экране.
        try:
            modal = active_media_modal(page, timeout_ms=3000)
            create_button = modal.locator(
                ".media-toolbar-primary.search-form button.media-button-gallery"
            )
            still_visible = create_button.count() > 0 and is_visible(create_button)
            if log:
                log(
                    "gallery.create_transition_not_detected",
                    attempt=attempt,
                    create_button_still_visible=still_visible,
                    insert_button_count=modal.locator("button.media-button-insert").count(),
                    last_error=last_error,
                )
            if not still_visible:
                raise RuntimeError(
                    "Кнопка создания исчезла, но экран вставки галереи не появился."
                )
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
            if log:
                log("gallery.modal_state_after_click", attempt=attempt, error=last_error)

        if attempt < attempts:
            page.wait_for_timeout(1200)

    # Снимок последнего состояния для читаемой ошибки.
    try:
        modal = active_media_modal(page, timeout_ms=3000)
        final_rows = attachment_rows(page, modal)
        final_button_state = modal.locator(
            ".media-toolbar-primary.search-form button.media-button-gallery"
        ).evaluate(
            """el => ({
                text:(el.innerText||'').trim(),
                disabled:!!el.disabled,
                ariaDisabled:el.getAttribute('aria-disabled'),
                className:el.className||'',
                visible:!!(el.offsetWidth||el.offsetHeight||el.getClientRects().length)
            })"""
        )
        selected_ids = [
            str(row.get("id")) for row in final_rows
            if row.get("checked") == "true" or "selected" in str(row.get("className", "")).split()
        ]
    except Exception as exc:
        final_button_state = {"diagnostic_error": str(exc)}
        selected_ids = []

    raise RuntimeError(
        "Не удалось нажать «Создать новую галерею» и перейти к экрану вставки. "
        f"Ожидалось ID: {expected_ids}; выделено ID: {selected_ids}; "
        f"состояние кнопки: {final_button_state}; последняя ошибка: {last_error}"
    )


def upload_and_insert_gallery(
    page: Any,
    photo_paths: list[Path],
    log: Any | None = None,
) -> tuple[str, list[str], int]:
    if not photo_paths:
        return "", [], 0

    def emit(event: str, **details: Any) -> None:
        if log:
            log(event, **details)
        else:
            print(f"[GALLERY] {event}: {details}")

    for path in photo_paths:
        if not path.is_file():
            raise RuntimeError(f"Файл фотографии не найден: {path}")

    emit(
        "gallery.start",
        photo_count=len(photo_paths),
        files=[{"name": p.name, "bytes": p.stat().st_size} for p in photo_paths],
    )

    textarea = switch_to_text_mode(page)
    textarea.fill("")
    emit("gallery.editor_cleared", mode="text")

    one_visible(page, "#insert-media-button").click()
    emit("gallery.add_media_clicked")
    modal = active_media_modal(page)
    emit("gallery.modal_opened", visible_modal_count=page.locator(".media-modal:visible").count())

    upload_tab = modal.locator("#menu-item-upload")
    if upload_tab.count() == 1 and upload_tab.get_attribute("aria-selected") != "true":
        upload_tab.click()
    emit("gallery.upload_tab_selected")

    file_inputs = modal.locator('input[type="file"]')
    if file_inputs.count() == 0:
        file_inputs = page.locator('input[type="file"]')
    if file_inputs.count() == 0:
        raise RuntimeError("В медиамодальном окне не найден input[type=file].")

    file_inputs.last.set_input_files([str(path.resolve()) for path in photo_paths])
    emit("gallery.files_submitted_to_wordpress", input_count=file_inputs.count())

    expected_stems = [path.stem for path in photo_paths]
    upload_deadline = time.monotonic() + 120
    matched_rows: dict[str, dict[str, Any]] = {}
    last_progress_signature = None
    last_progress_log = 0.0

    while time.monotonic() < upload_deadline:
        modal = active_media_modal(page, timeout_ms=2000)
        rows = attachment_rows(page, modal)
        matched_rows = {}

        for stem in expected_stems:
            candidates = [row for row in rows if row_matches_stem(row, stem)]
            # При повторных запусках в медиатеке могут быть одноимённые файлы.
            # Берём первый подходящий элемент текущего списка, но ждём save-ready.
            ready_candidates = [
                row for row in candidates
                if attachment_row_is_upload_ready(row)
            ]
            selected_candidates = [
                row for row in ready_candidates
                if attachment_row_is_selected(row)
            ]
            pool = selected_candidates or ready_candidates
            ready_candidate = (
                max(pool, key=attachment_id_sort_key) if pool else None
            )
            if ready_candidate:
                matched_rows[stem] = ready_candidate

        uploading_rows = [
            row for row in rows
            if any(
                flag in str(row.get("className", "")).split()
                for flag in ("uploading", "upload-error", "upload-failed")
            )
        ]
        signature = (
            len(matched_rows),
            len(expected_stems),
            len(uploading_rows),
            tuple(sorted((stem, row.get("id")) for stem, row in matched_rows.items())),
        )
        now = time.monotonic()
        if signature != last_progress_signature or now - last_progress_log >= 3:
            emit(
                "gallery.upload_progress",
                ready_files=len(matched_rows),
                expected_files=len(expected_stems),
                uploading_or_failed_rows=len(uploading_rows),
                ready_attachment_ids=[row.get("id") for row in matched_rows.values()],
                uploading_rows=[
                    {"id": row.get("id"), "aria": row.get("aria"), "className": row.get("className")}
                    for row in uploading_rows[:10]
                ],
            )
            last_progress_signature = signature
            last_progress_log = now

        if len(matched_rows) == len(expected_stems):
            break
        page.wait_for_timeout(500)

    missing = [stem for stem in expected_stems if stem not in matched_rows]
    if missing:
        diagnostics = attachment_rows(page, active_media_modal(page))
        raise RuntimeError(
            "WordPress не подтвердил завершение загрузки всех фотографий "
            "в состоянии save-ready. "
            f"Не готовы: {missing}. Элементы медиабиблиотеки: {diagnostics[:15]}"
        )

    attachment_ids = [str(matched_rows[stem]["id"]) for stem in expected_stems]
    if any(not item.isdigit() for item in attachment_ids):
        raise RuntimeError(f"WordPress вернул некорректные ID вложений: {attachment_ids}")

    emit(
        "gallery.uploads_complete",
        count=len(attachment_ids),
        attachment_ids=attachment_ids,
        states={stem: matched_rows[stem].get("className") for stem in expected_stems},
    )

    # Переходим на вкладку создания галереи. WordPress может повторно отрисовать
    # список и выдать другим экземплярам тех же файлов новые attachment ID.
    modal = active_media_modal(page)
    gallery_tab = modal.locator("#menu-item-gallery")
    if gallery_tab.count() != 1:
        raise RuntimeError("В медиабиблиотеке не найдена вкладка «Создать галерею».")
    if gallery_tab.get_attribute("aria-selected") != "true":
        gallery_tab.click()
    page.wait_for_function(
        """() => {
            const modal = [...document.querySelectorAll('.media-modal')]
              .filter(el => {
                const s=getComputedStyle(el), r=el.getBoundingClientRect();
                return s.display!=='none' && s.visibility!=='hidden' && r.width>0 && r.height>0;
              }).at(-1);
            return modal?.querySelector('#menu-item-gallery')?.getAttribute('aria-selected') === 'true';
        }""",
        timeout=15000,
    )
    emit("gallery.gallery_tab_selected")

    # Повторно разрешаем имена -> ID уже на фактическом экране галереи.
    gallery_deadline = time.monotonic() + 30000
    gallery_rows: list[dict[str, Any]] = []
    gallery_map: dict[str, dict[str, Any]] = {}
    while time.monotonic() < gallery_deadline:
        modal = active_media_modal(page, timeout_ms=3000)
        gallery_rows = attachment_rows(page, modal)
        gallery_map = resolve_gallery_attachment_rows(gallery_rows, expected_stems)
        if len(gallery_map) == len(expected_stems):
            break
        emit(
            "gallery.gallery_view_waiting_for_attachments",
            matched=len(gallery_map),
            expected=len(expected_stems),
            missing=[stem for stem in expected_stems if stem not in gallery_map],
        )
        page.wait_for_timeout(500)

    missing_stems = [stem for stem in expected_stems if stem not in gallery_map]
    if missing_stems:
        raise RuntimeError(
            "На вкладке «Создать галерею» не найдены все загруженные фотографии "
            f"в состоянии save-ready. Не найдены: {missing_stems}. "
            f"Элементы DOM: {gallery_rows[:20]}"
        )

    # Используем ID именно тех элементов, которые WordPress сейчас показывает.
    # Порядок оставляем исходным — как в публикации VK.
    gallery_attachment_ids = [
        str(gallery_map[stem].get("id")) for stem in expected_stems
    ]
    if any(not value.isdigit() for value in gallery_attachment_ids):
        raise RuntimeError(
            f"На вкладке галереи обнаружены некорректные ID: {gallery_attachment_ids}"
        )
    if len(set(gallery_attachment_ids)) != len(expected_stems):
        raise RuntimeError(
            "WordPress сопоставил нескольким фотографиям один ID: "
            f"{gallery_attachment_ids}"
        )

    emit(
        "gallery.gallery_view_attachments_resolved",
        upload_stage_ids=attachment_ids,
        gallery_view_ids=gallery_attachment_ids,
        mapping={
            stem: {
                "id": gallery_map[stem].get("id"),
                "aria": gallery_map[stem].get("aria"),
                "className": gallery_map[stem].get("className"),
            }
            for stem in expected_stems
        },
    )
    attachment_ids = gallery_attachment_ids

    # Оставляем выделенными ровно эти фотографии. Если в медиамодальном окне
    # сохранились посторонние выделения, сначала сбрасываем их.
    modal = active_media_modal(page)
    target_ids = set(attachment_ids)
    current_rows = attachment_rows(page, modal)
    current_selected_ids = selected_attachment_ids(current_rows)
    extras = current_selected_ids - target_ids
    if extras:
        clear_button = modal.locator(".clear-selection")
        if clear_button.count() and is_visible(clear_button):
            emit(
                "gallery.clear_unexpected_selection",
                extra_selected_ids=sorted(extras),
            )
            clear_button.click(timeout=10000)
            page.wait_for_function(
                """() => {
                    const modal = [...document.querySelectorAll('.media-modal')]
                      .filter(el => {
                        const s=getComputedStyle(el), r=el.getBoundingClientRect();
                        return s.display!=='none' && s.visibility!=='hidden' && r.width>0 && r.height>0;
                      }).at(-1);
                    return !modal?.querySelector(
                      'li.attachment[aria-checked="true"], li.attachment.selected'
                    );
                }""",
                timeout=10000,
            )
            current_selected_ids = set()
        else:
            raise RuntimeError(
                "В медиабиблиотеке выделены посторонние фотографии, "
                f"но кнопка сброса не найдена: {sorted(extras)}"
            )

    for index, attachment_id in enumerate(attachment_ids, start=1):
        modal = active_media_modal(page)
        item = modal.locator(f'li.attachment[data-id="{attachment_id}"]').first
        item.wait_for(state="visible", timeout=15000)
        row_state = item.evaluate(
            """el => ({
                id: el.getAttribute('data-id'),
                aria: el.getAttribute('aria-checked'),
                className: el.className || '',
                label: el.getAttribute('aria-label') || ''
            })"""
        )
        selected = (
            row_state.get("aria") == "true"
            or "selected" in str(row_state.get("className", "")).split()
        )
        if not selected:
            emit(
                "gallery.select_photo",
                index=index,
                attachment_id=attachment_id,
                label=row_state.get("label"),
            )
            item.click(timeout=10000)
            page.wait_for_function(
                """(id) => {
                    const modal = [...document.querySelectorAll('.media-modal')]
                      .filter(el => {
                        const s=getComputedStyle(el), r=el.getBoundingClientRect();
                        return s.display!=='none' && s.visibility!=='hidden' && r.width>0 && r.height>0;
                      }).at(-1);
                    const el = modal?.querySelector(`li.attachment[data-id="${id}"]`);
                    return !!el && (
                      el.getAttribute('aria-checked') === 'true'
                      || el.classList.contains('selected')
                    );
                }""",
                arg=attachment_id,
                timeout=10000,
            )
        emit(
            "gallery.photo_selected",
            index=index,
            attachment_id=attachment_id,
            label=row_state.get("label"),
        )

    modal = active_media_modal(page)
    final_rows = attachment_rows(page, modal)
    final_selected_ids = selected_attachment_ids(final_rows)
    if final_selected_ids != target_ids:
        raise RuntimeError(
            "Перед созданием галереи выделены не те вложения. "
            f"Ожидалось: {sorted(target_ids)}; фактически: {sorted(final_selected_ids)}"
        )
    emit(
        "gallery.selection_verified",
        selected_count=len(final_selected_ids),
        selected_ids=[value for value in attachment_ids if value in final_selected_ids],
    )

    columns = choose_gallery_columns(len(attachment_ids))
    emit(
        "gallery.all_photos_selected",
        expected_count=len(attachment_ids),
        columns=columns,
    )

    modal, insert_button = click_create_gallery_with_retry(
        page,
        expected_ids=attachment_ids,
        attempts=4,
        log=log,
    )

    # Настройки галереи могут находиться в новом состоянии того же modal.
    modal = active_media_modal(page)
    insert_button = modal.locator("button.media-button-insert")
    insert_button.wait_for(state="visible", timeout=20000)
    emit("gallery.insert_button_visible")

    column_selectors = (
        'select[data-setting="columns"]',
        "select#columns",
        'select[name="columns"]',
    )
    for selector in column_selectors:
        select = modal.locator(selector)
        if select.count() == 1 and select.is_visible():
            available = select.locator("option").evaluate_all(
                "(nodes) => nodes.map(node => node.value)"
            )
            if str(columns) in available:
                select.select_option(str(columns))
                emit("gallery.columns_set", columns=columns, selector=selector)
            break

    insert_button.click(timeout=15000)
    emit("gallery.insert_clicked")
    try:
        modal.wait_for(state="hidden", timeout=20000)
    except PWTimeout:
        if is_visible(active_media_modal(page, timeout_ms=1000)):
            raise RuntimeError("Медиамодальное окно не закрылось после вставки галереи.")

    textarea = switch_to_text_mode(page)
    inserted_content = textarea.input_value()
    shortcodes = re.findall(r"\[gallery[^\]]*\]", inserted_content)
    expected_ids = ",".join(attachment_ids)
    gallery_shortcode = next(
        (
            shortcode for shortcode in shortcodes
            if all(attachment_id in shortcode for attachment_id in attachment_ids)
        ),
        "",
    )
    if not gallery_shortcode:
        gallery_shortcode = f'[gallery ids="{expected_ids}" columns="{columns}"]'

    emit(
        "gallery.completed",
        shortcode=gallery_shortcode,
        attachment_ids=attachment_ids,
        columns=columns,
    )
    return gallery_shortcode, attachment_ids, columns


def active_media_modal(page: Any, timeout_ms: int = 15000) -> Any:
    """Возвращает последнее видимое окно WordPress Media Modal."""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        modals = page.locator(".media-modal")
        visible = []
        for index in range(modals.count()):
            candidate = modals.nth(index)
            if is_visible(candidate):
                visible.append(index)
        if visible:
            return modals.nth(visible[-1])
        page.wait_for_timeout(200)
    raise PWTimeout(
        f"Не найдено видимое окно .media-modal за {timeout_ms} мс "
        f"(в DOM: {page.locator('.media-modal').count()})."
    )


def set_featured_image(page: Any) -> str:
    """
    Устанавливает первое фото из списка вкладки «Изображение записи».

    Окно открывается через «Добавить медиафайл», как в ручной инструкции
    редактора. Это позволяет не зависеть от отдельной кнопки #set-post-thumbnail.
    """
    post_image_box = page.locator("#postimagediv")
    if post_image_box.count() != 1:
        raise RuntimeError("Не найден блок «Изображение записи» WordPress.")

    try:
        if "closed" in (post_image_box.get_attribute("class") or "").split():
            header = post_image_box.locator(".postbox-header")
            if header.count() == 1:
                header.click()
    except Exception:
        pass

    modal = None
    try:
        # Используем именно кнопку «Добавить медиафайл» из редактора.
        one_visible(page, "#insert-media-button").click()
        modal = active_media_modal(page)

        featured_tab = modal.locator("#menu-item-featured-image")
        featured_tab.wait_for(state="visible", timeout=10000)
        if featured_tab.get_attribute("aria-selected") != "true":
            featured_tab.click()

        # Вкладка может подгружать медиатеку асинхронно.
        attachments = modal.locator("li.attachment[data-id]")
        attachments.first.wait_for(state="visible", timeout=20000)
        item = attachments.first
        item.scroll_into_view_if_needed(timeout=5000)

        attachment_id = (item.get_attribute("data-id") or "").strip()
        if not attachment_id.isdigit():
            raise RuntimeError(
                "Первый элемент вкладки «Изображение записи» не содержит корректный ID."
            )

        classes = item.get_attribute("class") or ""
        selected = (
            item.get_attribute("aria-checked") == "true"
            or "selected" in classes.split()
        )
        if not selected:
            item.click(timeout=10000)

        # Подтверждаем, что WordPress действительно выделил выбранный файл.
        page.wait_for_function(
            """(id) => {
                const modal = [...document.querySelectorAll('.media-modal')]
                    .filter(el => {
                        const s = getComputedStyle(el);
                        const r = el.getBoundingClientRect();
                        return s.display !== 'none' && s.visibility !== 'hidden'
                            && r.width > 0 && r.height > 0;
                    }).at(-1);
                const item = modal?.querySelector(`li.attachment[data-id="${id}"]`);
                return item && (
                    item.getAttribute('aria-checked') === 'true'
                    || item.classList.contains('selected')
                );
            }""",
            arg=attachment_id,
            timeout=10000,
        )

        select_button = modal.locator("button.media-button-select")
        select_button.wait_for(state="visible", timeout=10000)
        if select_button.is_disabled():
            raise RuntimeError("Кнопка «Установить изображение записи» неактивна.")
        select_button.click()

        modal.wait_for(state="hidden", timeout=15000)

        # Проверяем, что WordPress сохранил именно выбранный ID обложки.
        thumbnail_input = page.locator("#_thumbnail_id")
        if thumbnail_input.count() == 1:
            page.wait_for_function(
                "(id) => document.querySelector('#_thumbnail_id')?.value === id",
                arg=attachment_id,
                timeout=10000,
            )
        else:
            remove_link = page.locator("#postimagediv #remove-post-thumbnail")
            preview_image = page.locator("#postimagediv .inside img")
            if remove_link.count() == 0 and preview_image.count() == 0:
                raise RuntimeError(
                    "WordPress не подтвердил установку изображения записи."
                )

        return attachment_id

    except Exception:
        # Если шаг с обложкой не удался, закрываем модальное окно, чтобы
        # последующее заполнение текста и метаданных могло продолжиться.
        try:
            if modal is not None and is_visible(modal):
                close_button = modal.locator(
                    "button.media-modal-close, .media-modal-close"
                )
                if close_button.count() and is_visible(close_button.first):
                    close_button.first.click(timeout=3000)
                else:
                    page.keyboard.press("Escape")
            else:
                page.keyboard.press("Escape")
            page.wait_for_timeout(300)
        except Exception:
            pass
        raise

def text_to_html(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    paragraphs = re.split(r"\n\s*\n", text)
    rendered = []
    for paragraph in paragraphs:
        lines = [escape(line.strip()) for line in paragraph.splitlines() if line.strip()]
        if lines:
            rendered.append("<p>" + "<br />\n".join(lines) + "</p>")
    return "\n\n".join(rendered)


def compose_post_html(data: dict[str, Any], gallery_shortcode: str) -> str:
    parts: list[str] = []
    # По согласованному порядку: сначала видеоплеер, затем фотогалерея, затем текст.
    for video in data.get("videos", []):
        iframe = video.get("embed_html_candidate")
        if iframe:
            parts.append(iframe)
    if gallery_shortcode:
        parts.append(gallery_shortcode)
    body_html = text_to_html(data.get("text", ""))
    if body_html:
        parts.append(body_html)
    source_marker = f"<!-- volrota-vk-source:{data['post_id']} -->"
    parts.append(source_marker)
    return "\n\n".join(parts)


def set_post_category(page: Any, category_name: str) -> None:
    pattern = re.compile(rf"^\s*{re.escape(category_name)}\s*$")
    labels = page.locator("#categorychecklist label").filter(has_text=pattern)
    if labels.count() != 1:
        raise RuntimeError(
            f"Не найдена единственная рубрика «{category_name}». "
            "Проверьте название категории; черновик не сохранялся."
        )
    checkbox = labels.locator('input[type="checkbox"]')
    checkbox.check()
    chosen_value = checkbox.get_attribute("value")
    for other in page.locator("#categorychecklist input[type='checkbox']:checked").all():
        if other.get_attribute("value") != chosen_value:
            other.uncheck()


def set_post_tags(page: Any, tags: list[str]) -> None:
    tags = list(dict.fromkeys(tag.strip() for tag in tags if tag.strip()))
    if not tags:
        return
    one_visible(page, "#new-tag-post_tag").fill(", ".join(tags))
    one_visible(page, "#tagsdiv-post_tag .tagadd").click()


def set_post_date(page: Any, published_at: str) -> None:
    parsed = datetime.fromisoformat(published_at)
    one_visible(page, "#submitdiv .edit-timestamp").click()
    values = {
        "mm": f"{parsed.month:02d}",
        "jj": f"{parsed.day:02d}",
        "aa": f"{parsed.year:04d}",
        "hh": f"{parsed.hour:02d}",
        "mn": f"{parsed.minute:02d}",
    }
    for key, value in values.items():
        field = one_visible(page, "#timestampdiv #" + key)
        if key == "mm":
            field.select_option(value)
        else:
            field.fill(value)
    one_visible(page, "#timestampdiv .save-timestamp").click()


def check_duplicate_title(page: Any, title: str) -> None:
    query = urlencode({"s": title, "post_type": "post", "post_status": "all"})
    page.goto(SITE + "/wp-admin/edit.php?" + query, wait_until="domcontentloaded", timeout=90000)
    require_admin(page)
    page.locator("#the-list").wait_for(state="attached", timeout=20000)
    search = page.locator("#post-search-input")
    if search.count() != 1 or search.input_value() != title:
        raise RuntimeError("Не удалось подтвердить поиск дубликатов по заголовку.")
    existing_titles = [value.strip() for value in page.locator("#the-list a.row-title").all_text_contents()]
    if title.strip() in existing_titles:
        raise RuntimeError(
            "Запись с таким заголовком уже существует. "
            "Чтобы избежать дубликата, новая запись не создавалась."
        )


def verify_visual_editor(page: Any, data: dict[str, Any]) -> None:
    switch_to_visual_mode(page)
    if not data.get("videos"):
        return

    visual_html = page.evaluate(
        """() => {
            const editor = window.tinymce && window.tinymce.get('content');
            if (editor) return editor.getContent({format: 'raw'});
            const frame = document.querySelector('#content_ifr');
            return frame?.contentDocument?.body?.innerHTML || '';
        }"""
    ) or ""
    video_urls = [video.get("embed_url_candidate", "") for video in data["videos"]]
    if not any(url and url in visual_html for url in video_urls):
        # Если редактор изменил представление iframe, но видео видно, редактор сможет подтвердить это вручную.
        print("Внимание: URL видео не удалось автоматически обнаружить в HTML визуального редактора.")
        answer = input(
            "Проверьте визуально, отображается ли видеоплеер. "
            "Введите ДА для продолжения или НЕТ для остановки: "
        ).strip().upper()
        if answer not in {"ДА", "DA"}:
            raise RuntimeError("Проверка видеоплеера не подтверждена. Черновик не сохранялся.")
    else:
        print("Визуальный редактор содержит адрес видеоплеера VK.")


def save_as_draft(page: Any, title: str, final_html: str, data: dict[str, Any]) -> None:
    require_admin(page)
    if urlparse(page.url).path != "/wp-admin/post-new.php":
        raise RuntimeError("Открыта не страница создания новой записи.")
    status = page.locator("#original_post_status")
    if status.count() != 1 or status.input_value() not in ("auto-draft", "draft"):
        raise RuntimeError("Статус новой записи не подтверждён. Сохранение отменено.")

    title_field = one_visible(page, "#title")
    if title_field.input_value() != title:
        raise RuntimeError("Заголовок в редакторе не совпадает с исходным.")

    # Возвращаемся в режим «Текст», чтобы сохранить точный HTML, iframe и shortcode галереи.
    textarea = switch_to_text_mode(page)
    current_html = textarea.input_value()
    if final_html not in current_html and current_html != final_html:
        textarea.fill(final_html)
    else:
        textarea.fill(final_html)

    if data.get("videos") and "video_ext.php" not in textarea.input_value():
        raise RuntimeError("Перед сохранением в HTML редактора отсутствует iframe видео.")
    if data.get("photos") and "[gallery" not in textarea.input_value():
        raise RuntimeError("Перед сохранением в HTML редактора отсутствует shortcode галереи.")

    save_button = one_visible(page, "#save-post")
    # Кнопка #publish не используется ни при каких обстоятельствах.
    save_button.click()
    page.wait_for_url(
        re.compile(r"^https://volrota\.ru/wp-admin/post\.php(?:\?|$)"),
        timeout=45000,
    )
    require_admin(page)
    page.wait_for_function(
        "document.querySelector('#original_post_status')?.value === 'draft'",
        timeout=20000,
    )
    if page.locator("#title").input_value() != title:
        raise RuntimeError("После сохранения заголовок не совпадает.")
    textarea = switch_to_text_mode(page)
    saved_html = textarea.input_value()
    if data.get("videos") and "video_ext.php" not in saved_html:
        raise RuntimeError("После сохранения в записи не найден iframe видео.")
    if data.get("photos") and "[gallery" not in saved_html:
        raise RuntimeError("После сохранения в записи не найдена галерея.")
    print("\nУСПЕХ: WordPress подтвердил статус draft.")
    print("Заголовок, дата и содержимое сохранены. Публикация не выполнялась.")


def run_self_tests() -> int:
    tests = [
        ("tooltip date", normalize_datetime("29 ноя 2026, 13:47 309 просмотров") == "2026-11-29T13:47:00"),
        ("wall URL", parse_post_id("https://vk.ru/wall-158520732_22605") == "-158520732_22605"),
        ("gallery columns 7 photos", choose_gallery_columns(7) == 3),
        ("gallery columns 2 photos", choose_gallery_columns(2) == 2),
        ("attachment upload ready", attachment_row_is_upload_ready({"className": "attachment save-ready selected details"})),
        ("attachment upload pending", not attachment_row_is_upload_ready({"className": "attachment uploading"})),
        ("gallery prefers selected current duplicate", (
            resolve_gallery_attachment_rows(
                [
                    {"id": "54381", "aria": "photo_01_457287476", "className": "attachment save-ready"},
                    {"id": "54390", "aria": "photo_01_457287476", "checked": "true", "className": "attachment selected save-ready"},
                    {"id": "54391", "aria": "photo_02_457287477", "checked": "true", "className": "attachment selected save-ready"},
                ],
                ["photo_01_457287476", "photo_02_457287477"],
            )["photo_01_457287476"]["id"] == "54390"
        )),
        ("gallery falls back to newest ready duplicate", (
            resolve_gallery_attachment_rows(
                [
                    {"id": "54381", "aria": "photo_01_457287476", "className": "attachment save-ready"},
                    {"id": "54390", "aria": "photo_01_457287476", "className": "attachment save-ready"},
                ],
                ["photo_01_457287476"],
            )["photo_01_457287476"]["id"] == "54390"
        )),
        ("gallery selection ID set", (
            selected_attachment_ids([
                {"id": "54390", "checked": "true", "className": "attachment selected"},
                {"id": "54391", "checked": "false", "className": "attachment"},
            ]) == {"54390"}
        )),
        ("video before gallery before text", (
            compose_post_html({
                "post_id": "-1_2",
                "videos": [{"embed_html_candidate": '<iframe src="https://vk.com/video_ext.php?oid=-1&id=2"></iframe>'}],
                "text": "Текст новости",
            }, '[gallery ids="10,11" columns="2"]'
            ).find("<iframe")
            < compose_post_html({
                "post_id": "-1_2",
                "videos": [{"embed_html_candidate": '<iframe src="https://vk.com/video_ext.php?oid=-1&id=2"></iframe>'}],
                "text": "Текст новости",
            }, '[gallery ids="10,11" columns="2"]'
            ).find("[gallery")
            < compose_post_html({
                "post_id": "-1_2",
                "videos": [{"embed_html_candidate": '<iframe src="https://vk.com/video_ext.php?oid=-1&id=2"></iframe>'}],
                "text": "Текст новости",
            }, '[gallery ids="10,11" columns="2"]'
            ).find("Текст новости")
        )),
    ]
    failed = 0
    for name, passed in tests:
        print(f"{'PASS' if passed else 'FAIL'}: {name}")
        failed += 0 if passed else 1
    print(f"\nSelf-test: {len(tests) - failed}/{len(tests)} passed.")
    return 0 if failed == 0 else 1


def capture_wordpress_failure_diagnostics(
    page: Any,
    output_path: Path,
    stage: str,
) -> dict[str, str]:
    """Сохраняет скриншот, HTML и структурированный снимок DOM при ошибке."""
    base = output_path.with_name(output_path.stem + "_debug")
    artifacts: dict[str, str] = {}
    try:
        screenshot_path = base.with_suffix(".png")
        page.screenshot(path=str(screenshot_path), full_page=True, timeout=20000)
        artifacts["screenshot"] = str(screenshot_path)
    except Exception as exc:
        artifacts["screenshot_error"] = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
    try:
        modal_html = page.evaluate(
            """() => {
              const visible = el => {
                const s=getComputedStyle(el), r=el.getBoundingClientRect();
                return s.display!=='none' && s.visibility!=='hidden' && r.width>0 && r.height>0;
              };
              const modals=[...document.querySelectorAll('.media-modal')].filter(visible);
              return modals.length ? modals[modals.length-1].outerHTML : '';
            }"""
        )
        if modal_html:
            html_path = base.with_name(base.name + "_media_modal.html")
            html_path.write_text(modal_html, encoding="utf-8")
            artifacts["media_modal_html"] = str(html_path)
    except Exception as exc:
        artifacts["media_modal_html_error"] = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
    try:
        dom_state = page.evaluate(
            """() => {
              const visible = el => {
                const s=getComputedStyle(el), r=el.getBoundingClientRect();
                return s.display!=='none' && s.visibility!=='hidden' && r.width>0 && r.height>0;
              };
              const modals=[...document.querySelectorAll('.media-modal')].map((modal,index)=>({
                index, visible:visible(modal), className:modal.className,
                heading:modal.querySelector('.media-frame-title h1, .media-frame-title')?.innerText?.trim() || '',
                tabs:[...modal.querySelectorAll('[role=tab],.media-menu-item')].map(el=>({
                  id:el.id, text:(el.innerText||'').trim(), selected:el.getAttribute('aria-selected')
                })),
                buttons:[...modal.querySelectorAll('button')].filter(visible).map(el=>({
                  text:(el.innerText||'').trim(), className:el.className||'',
                  disabled:!!el.disabled, ariaDisabled:el.getAttribute('aria-disabled')
                })),
                selectedAttachments:[...modal.querySelectorAll('li.attachment[data-id]')]
                  .filter(el=>el.getAttribute('aria-checked')==='true'||el.classList.contains('selected'))
                  .map(el=>({id:el.getAttribute('data-id'),label:el.getAttribute('aria-label'),className:el.className}))
              }));
              return {
                url:location.href, title:document.title, modals,
                bodyText:(document.body?.innerText||'').slice(0,12000)
              };
            }"""
        )
        dom_path = base.with_suffix(".json")
        dom_path.write_text(json.dumps({"stage": stage, **dom_state}, ensure_ascii=False, indent=2), encoding="utf-8")
        artifacts["dom_json"] = str(dom_path)
    except Exception as exc:
        artifacts["dom_error"] = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
    return artifacts


def main() -> int:
    parser = argparse.ArgumentParser(
        description="VK -> WordPress: скачать медиа и сохранить публикацию как черновик."
    )
    parser.add_argument("post_url", nargs="?", help="Прямая ссылка на публикацию VK.")
    parser.add_argument("--profile-dir", type=Path, default=BASE / "browser-profile")
    parser.add_argument("--media-dir", type=Path, default=BASE / "media")
    parser.add_argument("--category", default=DEFAULT_CATEGORY)
    parser.add_argument("--output", type=Path, default=None, help="Путь для JSON-отчёта запуска.")
    parser.add_argument("--force", action="store_true", help="Не применять эвристики пропуска репостов/поздравлений/постов-картинок.")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return run_self_tests()
    if not args.post_url:
        parser.error("Укажите ссылку на публикацию VK.")

    post_id = parse_post_id(args.post_url)
    profile_dir = args.profile_dir.resolve()
    if not profile_dir.is_dir():
        raise RuntimeError(
            f"Не найдена папка профиля {profile_dir}. "
            "Создайте browser-profile и один раз авторизуйтесь в VK/WordPress."
        )

    media_dir = args.media_dir.resolve() / post_id
    output_path = (
        args.output.resolve()
        if args.output
        else BASE / f"vk_to_wp_{post_id.replace('-', 'minus')}_result.json"
    )
    log_path = output_path.with_suffix(".log")
    run_result: dict[str, Any] = {
        "post_id": post_id,
        "source": args.post_url,
        "status": "started",
        "wordpress_status": "not_started",
        "errors": [],
        "trace": [],
    }
    current_stage = "initialization"

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("", encoding="utf-8")
    except Exception:
        pass

    def log_event(event: str, **details: Any) -> None:
        nonlocal current_stage
        current_stage = event
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        record = {"timestamp": timestamp, "event": event, "details": details}
        run_result.setdefault("trace", []).append(record)
        line = f"[{timestamp}] {event}"
        if details:
            line += " | " + json.dumps(details, ensure_ascii=False, default=str)
        print(line, flush=True)
        try:
            with log_path.open("a", encoding="utf-8") as log_file:
                log_file.write(line + "\n")
        except Exception:
            pass

    def write_run_result() -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(run_result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    context = None
    page = None
    success = False

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(profile_dir),
            headless=False,
            args=["--autoplay-policy=user-gesture-required"],
            viewport={"width": 1440, "height": 1000},
        )
        context.set_default_timeout(15000)
        page = context.pages[-1] if context.pages else context.new_page()

        try:
            page.route("**/*", block_media_request)
            page.goto(args.post_url, wait_until="domcontentloaded", timeout=60000)
            print(f"Открыта публикация VK: {args.post_url}")
            print("Ожидание загрузки страницы: 5 секунд...")
            page.wait_for_timeout(5000)

            post_selector = f'[data-testid="post"][data-post-id="{post_id}"]'
            page.locator(post_selector).wait_for(state="visible", timeout=25000)
            data = snapshot_post(page, args.post_url, post_id)

            if data.get("photos"):
                download_result = download_photo_files(context, data["photos"], media_dir)
            else:
                download_result = {"downloaded": 0, "failed_or_unavailable": 0, "directory": str(media_dir)}

            if download_result["failed_or_unavailable"]:
                raise RuntimeError(
                    "Не все фотографии скачались. WordPress не открывается, чтобы не создавать неполную запись. "
                    f"Результат: {download_result}"
                )

            run_result.update(data)
            run_result["photo_download"] = download_result
            run_result["status"] = "vk_parsed"
            write_run_result()

            photo_paths = [
                Path(photo["downloaded_file"])
                for photo in data.get("photos", [])
                if photo.get("download_status") == "downloaded" and photo.get("downloaded_file")
            ]
            if len(photo_paths) != len(data.get("photos", [])):
                raise RuntimeError("Количество скачанных фотографий не совпадает с количеством вложений VK.")

            print("\nVK: данные получены.")
            print(f"Заголовок: {data['title']}")
            print(f"Дата: {data['published_at']}")
            print(f"Метки: {', '.join(data['hashtags']) if data['hashtags'] else 'нет'}")
            print(f"Фотографий скачано: {len(photo_paths)}")
            print(f"Видео найдено: {len(data['videos'])}")

            skip_reasons = should_skip_post(data, force=args.force)
            if skip_reasons:
                raise RuntimeError(
                    "Публикация пропущена по редакционным правилам: "
                    + "; ".join(skip_reasons)
                    + ". Для ручного обхода фильтра используйте --force."
                )

            # Убираем перехват VK-видеопотоков перед переходом в WordPress.
            page.unroute("**/*", block_media_request)
            log_event("wordpress.waiting_for_authorization")
            page = wait_for_wordpress_authorization(context, page)
            if page is None:
                print("Операция отменена пользователем. Черновик не создавался.")
                return 0

            require_admin(page)
            run_result["wordpress_status"] = "in_progress"
            log_event("wordpress.authorization_confirmed", url=page.url)
            page.goto(SITE + "/wp-admin/edit.php", wait_until="domcontentloaded", timeout=90000)
            log_event("wordpress.posts_list_opened", url=page.url)
            require_admin(page)
            check_duplicate_title(page, data["title"])

            page.goto(SITE + "/wp-admin/post-new.php", wait_until="domcontentloaded", timeout=90000)
            log_event("wordpress.new_post_editor_opened", url=page.url)
            require_admin(page)
            page.locator("#title").wait_for(state="visible", timeout=20000)
            if urlparse(page.url).path != "/wp-admin/post-new.php":
                raise RuntimeError("Не удалось открыть форму новой записи.")
            status = page.locator("#original_post_status")
            if status.count() != 1 or status.input_value() not in ("auto-draft", "draft"):
                raise RuntimeError("WordPress не подтвердил статус новой записи.")

            one_visible(page, "#title").fill(data["title"])
            log_event("wordpress.title_filled", title=data["title"])
            # Создаём галерею через стандартное окно «Добавить медиафайл».
            gallery_shortcode = ""
            attachment_ids: list[str] = []
            gallery_columns = 0
            featured_image_id = None
            if photo_paths:
                # Галерею вставляем прежним, уже проверенным способом.
                log_event("wordpress.gallery_workflow_started", photo_count=len(photo_paths))
                gallery_shortcode, attachment_ids, gallery_columns = upload_and_insert_gallery(
                    page, photo_paths, log=log_event
                )
                print(
                    f"Галерея создана: {len(attachment_ids)} фото, "
                    f"{gallery_columns} столбца(ов)."
                )

                # Обложку выбираем через «Добавить медиафайл» -> «Изображение записи».
                # Ошибка обложки не должна мешать заполнению текста и сохранению черновика.
                try:
                    featured_image_id = set_featured_image(page)
                    print(
                        "Изображение записи установлено. "
                        f"ID выбранного файла: {featured_image_id}."
                    )
                except Exception as exc:
                    warning = (
                        "Не удалось установить изображение записи: "
                        f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
                    )
                    run_result.setdefault("warnings", []).append(warning)
                    print(f"ПРЕДУПРЕЖДЕНИЕ: {warning}")
                    print("Продолжаем заполнение текста и сохранение черновика.")

            final_html = compose_post_html(data, gallery_shortcode)
            log_event(
                "wordpress.composing_post_content",
                html_characters=len(final_html),
                gallery_present=bool(gallery_shortcode),
                video_count=len(data.get("videos", [])),
            )
            textarea = switch_to_text_mode(page)
            textarea.fill(final_html)
            log_event("wordpress.post_content_filled", html_characters=len(final_html))

            set_post_category(page, args.category)
            log_event("wordpress.category_set", category=args.category)
            set_post_tags(page, data["hashtags"])
            log_event("wordpress.tags_set", hashtags=data["hashtags"])
            set_post_date(page, data["published_at"])
            log_event("wordpress.date_set", published_at=data["published_at"])

            # Возвращаемся в «Визуально» и проверяем отображение видео, если оно есть.
            verify_visual_editor(page, data)

            # Сохраняем точный HTML и shortcode галереи из режима «Текст».
            log_event("wordpress.saving_draft")
            save_as_draft(page, data["title"], final_html, data)
            log_event("wordpress.draft_saved")
            run_result["status"] = "completed"
            run_result["wordpress_status"] = "draft"
            run_result["wordpress_category"] = args.category
            run_result["wordpress_attachment_ids"] = attachment_ids
            run_result["gallery_columns"] = gallery_columns
            if featured_image_id:
                run_result["wordpress_featured_image_id"] = featured_image_id
            write_run_result()

            print(f"VK ID: {data['post_id']}")
            print(f"Дата в WordPress: {data['published_at']} (интерпретируется как время сайта)")
            print(f"ID медиафайлов WordPress: {', '.join(attachment_ids) if attachment_ids else 'нет'}")
            print("Браузер будет закрыт.")
            success = True
            return 0

        except KeyboardInterrupt:
            print("\nОперация прервана пользователем.")
            return 130
        except Exception as exc:
            run_result["status"] = "failed"
            run_result["last_stage"] = current_stage
            run_result["wordpress_status"] = (
                "in_progress" if run_result.get("wordpress_status") == "in_progress"
                else run_result.get("wordpress_status", "not_started")
            )
            error_text = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
            run_result["errors"].append(error_text)
            log_event("run.failed", stage=current_stage, error=error_text)
            try:
                write_run_result()
            except Exception:
                pass
            print(f"\nОШИБКА на этапе «{current_stage}»: {error_text}")
            print("Черновик мог не сохраниться. Не запускайте повторно, пока не проверите список записей.")
            if page is not None and not page.is_closed():
                try:
                    debug_artifacts = capture_wordpress_failure_diagnostics(
                        page, output_path, current_stage
                    )
                    run_result["debug_artifacts"] = debug_artifacts
                    traceback_path = output_path.with_name(output_path.stem + "_traceback.txt")
                    traceback_path.write_text(traceback.format_exc(), encoding="utf-8")
                    run_result["debug_artifacts"]["traceback"] = str(traceback_path)
                    write_run_result()
                    print("Диагностические файлы:")
                    for key, value in run_result["debug_artifacts"].items():
                        print(f"  {key}: {value}")
                    current = urlparse(page.url)
                    print("Текущая страница:", f"{current.scheme}://{current.hostname or ''}{current.path}")
                    input("Браузер оставлен открытым для диагностики. Нажмите Enter для закрытия: ")
                except Exception as debug_exc:
                    print("Не удалось сохранить часть диагностики:", str(debug_exc).splitlines()[0])
            return 1
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nОперация прервана.")
        raise SystemExit(130)
    except Exception as exc:
        print(f"\nОшибка запуска: {str(exc).splitlines()[0]}")
        raise SystemExit(1)
