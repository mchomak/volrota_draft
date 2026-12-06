"""
Volrota VK Parser v4
Read-only extraction of one VK wall post:
- post ID, title and full text;
- exact publication date/time from hover tooltip;
- hashtags;
- photo/video IDs and order;
- image URL candidates and optional photo downloads;
- VK video embed-code candidates.

No likes, comments, reposts, publishing or account modifications are performed.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import html
import json
import mimetypes
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright


BASE = Path(__file__).resolve().parents[1]
DEFAULT_POST_URL = "https://vk.ru/wall-158520732_22522"
DEFAULT_OUTPUT = BASE / "vk_test_result_v4.json"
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


def parse_post_id(url: str) -> str:
    parsed = urlparse(url)
    match = re.search(r"/wall(-?\d+_\d+)(?:$|[/?#])", parsed.path)
    if not match:
        query_post = parse_qs(parsed.query).get("w", [""])[0]
        match = re.fullmatch(r"wall(-?\d+_\d+)", query_post)
    if not match:
        raise ValueError("URL должен вести на публикацию VK, например /wall-123_456")
    return match.group(1)


def clean_text(raw: str) -> str:
    lines = [line.strip() for line in (raw or "").replace("\xa0", " ").splitlines()]
    result = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", result)


def extract_title(raw: str) -> str | None:
    return next((line.strip() for line in (raw or "").splitlines() if line.strip()), None)


def extract_hashtags(raw: str, dom_hashtags: list[str] | None = None) -> list[str]:
    values = dom_hashtags if dom_hashtags else HASHTAG_RE.findall(raw or "")
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))


def normalize_datetime(value: str) -> str | None:
    """Parse tooltip strings such as '29 ноя 2026, 13:47 309 просмотров'."""
    normalized = (value or "").replace("\xa0", " ").replace("ё", "е")
    match = DATE_RE.search(normalized)
    if not match or not match.group("hour"):
        return None

    month_word = match.group("month").lower()[:3]
    month = MONTHS.get(month_word)
    if not month:
        return None

    try:
        parsed = datetime(
            int(match.group("year")),
            month,
            int(match.group("day")),
            int(match.group("hour")),
            int(match.group("minute")),
        )
    except ValueError:
        return None
    return parsed.isoformat(timespec="seconds")


def normalize_date(value: str) -> str | None:
    normalized = (value or "").replace("\xa0", " ").replace("ё", "е")
    match = DATE_RE.search(normalized)
    if not match:
        return None
    month = MONTHS.get(match.group("month").lower()[:3])
    if not month:
        return None
    try:
        return datetime(
            int(match.group("year")), month, int(match.group("day"))
        ).date().isoformat()
    except ValueError:
        return None


def extract_media_ids(attribute_sets: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Extract unique photo/video IDs while preserving their DOM order."""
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

        for key in candidates:
            if key in seen:
                continue
            seen.add(key)
            media.append({
                "type": key[0],
                "owner_id": key[1],
                "media_id": key[2],
                "order": len(media) + 1,
            })
    return media


def block_media_request(route: Any) -> None:
    """Block video playback/streams, but allow HTML, scripts, styles and images."""
    request = route.request
    url = request.url.lower()
    is_video_player = "video_ext.php" in url
    is_media_payload = (
        request.resource_type == "media"
        or bool(MEDIA_URL_RE.search(url))
    )
    if is_video_player or is_media_payload:
        route.abort()
    else:
        route.continue_()


def _is_visible(element: Any) -> bool:
    try:
        return element.is_visible()
    except Exception:
        return False


def _expand_post_text(post: Any, page: Any) -> bool:
    """Click only an explicit text-expansion control inside this post."""
    expanded = False
    controls = post.locator("button, [role='button'], a")
    for index in range(min(controls.count(), 80)):
        control = controls.nth(index)
        if not _is_visible(control):
            continue
        try:
            label = clean_text(control.inner_text(timeout=1000))
            aria = control.get_attribute("aria-label") or ""
            candidate = f"{label} {aria}".strip()
            if EXPAND_RE.search(candidate):
                control.click(timeout=2500)
                page.wait_for_timeout(350)
                expanded = True
        except Exception:
            continue
    return expanded


def _collect_text(post: Any) -> tuple[str, dict[str, Any]]:
    selector_order = (
        '[data-testid="showmoretext"]',
        '[data-testid="post-text"]',
        ".wall_post_text",
    )
    found: list[tuple[str, str]] = []
    counts: dict[str, int] = {}

    for selector in selector_order:
        locator = post.locator(selector)
        counts[selector] = locator.count()
        for index in range(min(locator.count(), 10)):
            node = locator.nth(index)
            if _is_visible(node):
                try:
                    value = clean_text(node.inner_text(timeout=2000))
                    if value:
                        found.append((selector, value))
                except Exception:
                    pass

    unique_values = list(dict.fromkeys(value for _, value in found))
    if unique_values:
        # Prefer the fullest visible text block; avoid concatenating nested duplicates.
        text = max(unique_values, key=len)
    else:
        text = ""

    return text, {
        "text_selector_counts": counts,
        "visible_text_blocks": len(found),
        "text_characters": len(text),
    }


def _collect_date_candidates(page: Any, post: Any, post_id: str) -> tuple[list[str], list[dict[str, str]]]:
    """Hover the post date and collect both anchor attributes and visible tooltip text."""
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
            anchor_values = selected.evaluate(
                """a => {
                    const out = [];
                    const add = (source, value) => {
                        if (value && String(value).trim()) {
                            out.push({source, text: String(value).trim()});
                        }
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
            details.extend({"source": item["source"], "text": item["text"]} for item in anchor_values)
        except Exception:
            pass

    # VK may render the tooltip in a portal outside the post and not expose it
    # through aria-describedby. Inspect visible tooltip-like elements globally.
    try:
        tooltip_values = page.evaluate(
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
        details.extend({"source": item["source"], "text": item["text"]} for item in tooltip_values)
    except Exception:
        pass

    # De-duplicate without losing the source that tells us where the value came from.
    seen: set[tuple[str, str]] = set()
    clean_details: list[dict[str, str]] = []
    for item in details:
        key = (item["source"], item["text"])
        if key not in seen:
            seen.add(key)
            clean_details.append(item)

    candidates = list(dict.fromkeys(item["text"] for item in clean_details))
    return candidates, clean_details


def _collect_dom_media(post: Any) -> dict[str, Any]:
    """Read media IDs and image URL candidates from this post's DOM only."""
    return post.evaluate(
        """root => {
            const unique = values => [...new Set(values.filter(Boolean))];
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
            const photoNodes = [...root.querySelectorAll('[data-photo]')].map((node, index) => {
                const imgs = node.matches('img') ? [node] : [...node.querySelectorAll('img')];
                return {
                    value: node.getAttribute('data-photo') || '',
                    order: index + 1,
                    image_candidates: imgs.flatMap(urlsOf)
                };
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


def _photo_key_from_attribute(name: str, value: str) -> tuple[int, int] | None:
    if name.lower() == "data-photo":
        match = DIRECT_MEDIA_ID_RE.fullmatch(value or "")
        if match:
            return int(match.group(1)), int(match.group(2))
    for match in MEDIA_RE.finditer(value or ""):
        if match.group("type").lower() == "photo":
            return int(match.group("owner")), int(match.group("id"))
    return None


def attach_photo_urls(
    media: list[dict[str, Any]],
    dom_media: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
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
                bucket.append({
                    "url": url,
                    "width": int(candidate.get("width") or 0),
                })
                known.add(url)

    for node in dom_media.get("photo_nodes", []):
        key = _photo_key_from_attribute("data-photo", node.get("value", ""))
        add_urls(key, node.get("image_candidates", []))

    for image in dom_media.get("image_candidates", []):
        keys: set[tuple[int, int]] = set()
        for attrs in image.get("ancestor_attributes", []):
            for name, value in attrs.items():
                key = _photo_key_from_attribute(name, value)
                if key:
                    keys.add(key)
        for key in keys:
            add_urls(key, image.get("urls", []))

    for photo in photos:
        key = (photo["owner_id"], photo["media_id"])
        candidates = by_key.get(key, [])
        candidates.sort(key=lambda item: item.get("width", 0), reverse=True)
        photo["image_urls"] = candidates
        photo["download_status"] = "pending" if candidates else "url_not_found"
        photo["downloaded_file"] = None

    diagnostics = {
        "photo_dom_nodes": len(dom_media.get("photo_nodes", [])),
        "image_elements_in_post": len(dom_media.get("image_candidates", [])),
        "photos_with_image_urls": sum(bool(item["image_urls"]) for item in photos),
    }
    return photos, diagnostics


def _image_extension(content_type: str, body: bytes, url: str) -> str | None:
    if body.startswith(b"\\xff\\xd8\\xff"):
        return ".jpg"
    if body.startswith(b"\\x89PNG\\r\\n\\x1a\\n"):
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


def download_photo_files(
    context: Any,
    photos: list[dict[str, Any]],
    media_dir: Path,
) -> dict[str, Any]:
    media_dir.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    failed = 0

    for photo in photos:
        candidates = photo.get("image_urls", [])
        if not candidates:
            photo["download_status"] = "url_not_found"
            failed += 1
            continue

        last_error = "Не удалось скачать ни один URL изображения."
        saved = False
        for candidate in candidates:
            url = candidate["url"]
            try:
                response = context.request.get(
                    url,
                    timeout=30000,
                    headers={"Referer": "https://vk.ru/"},
                )
                if not response.ok:
                    last_error = f"HTTP {response.status}"
                    continue
                body = response.body()
                if not body:
                    last_error = "Пустой ответ изображения."
                    continue
                if len(body) > MAX_IMAGE_BYTES:
                    last_error = f"Файл превышает лимит {MAX_IMAGE_BYTES // (1024 * 1024)} МБ."
                    continue

                content_type = response.headers.get("content-type", "")
                extension = _image_extension(content_type, body, url)
                if not extension:
                    last_error = f"Ответ не распознан как изображение (Content-Type: {content_type})."
                    continue

                filename = (
                    f"photo_{int(photo['order']):02d}_"
                    f"{photo['media_id']}{extension}"
                )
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
    # Candidate embed URL; availability and WordPress iframe policy must be tested separately.
    url = f"https://vk.com/video_ext.php?oid={owner}&id={media_id}&autoplay=0"
    escaped_url = html.escape(url, quote=True)
    iframe = (
        f'<iframe src="{escaped_url}" width="853" height="480" '
        'frameborder="0" allow="encrypted-media; fullscreen; picture-in-picture" '
        'allowfullscreen></iframe>'
    )
    result = dict(video)
    result["embed_url_candidate"] = url
    result["embed_html_candidate"] = iframe
    result["embed_verified"] = False
    return result


def _post_snapshot(page: Any, source: str, post_id: str) -> dict[str, Any]:
    post = page.locator(f'[data-testid="post"][data-post-id="{post_id}"]')
    count = post.count()
    if count != 1:
        return {
            "source": source,
            "post_id": post_id,
            "post_container_found": False,
            "text": "",
            "date_candidates": [],
            "date_candidate_details": [],
            "media_attributes": [],
            "dom_media": {},
            "diagnostics": {"post_id_match_count": count},
        }

    post.wait_for(state="visible", timeout=25000)
    expanded = _expand_post_text(post, page)
    text, text_diagnostics = _collect_text(post)
    date_candidates, date_details = _collect_date_candidates(page, post, post_id)

    hashtags = [
        node.inner_text().strip()
        for node in post.locator('[data-testid="post-text-hashtag"]').all()
        if _is_visible(node)
    ]
    dom_media = _collect_dom_media(post)

    selector_counts = {
        selector: post.locator(selector).count()
        for selector in (
            '[data-testid="showmoretext"]',
            '[data-testid="post-text-hashtag"]',
            '[data-testid="post_date_block_preview"]',
            "[data-photo]",
            "[data-video]",
        )
    }
    diagnostics = {
        "post_id_match_count": count,
        "data_post_id_attribute_match_count": page.locator(
            f'[data-post-id="{post_id}"]'
        ).count(),
        "post_root_id": post.get_attribute("id"),
        "post_root_testid": post.get_attribute("data-testid"),
        "selector_counts": selector_counts,
        "date_candidate_count": len(date_candidates),
        "date_candidate_details": date_details,
        "text_expansion_clicked": expanded,
        **text_diagnostics,
    }
    return {
        "source": source,
        "post_id": post_id,
        "post_container_found": True,
        "text": text,
        "date_candidates": date_candidates,
        "date_candidate_details": date_details,
        "hashtags": hashtags,
        "media_attributes": dom_media.get("attributes", []),
        "dom_media": dom_media,
        "diagnostics": diagnostics,
    }


def build_result(snapshot: dict[str, Any]) -> dict[str, Any]:
    raw_text = clean_text(snapshot.get("text", ""))
    title = extract_title(raw_text)
    body = "\n".join(raw_text.splitlines()[1:]).strip() if title else ""

    date_candidates = snapshot.get("date_candidates", [])
    published_at = next(
        (
            normalized
            for candidate in date_candidates
            if (normalized := normalize_datetime(candidate))
        ),
        None,
    )
    published_date = next(
        (
            normalized
            for candidate in date_candidates
            if (normalized := normalize_date(candidate))
        ),
        None,
    )

    media = extract_media_ids(snapshot.get("media_attributes", []))
    photos, photo_diagnostics = attach_photo_urls(
        media, snapshot.get("dom_media", {})
    )
    videos = [
        build_video_embed(item)
        for item in media
        if item["type"] == "video"
    ]

    errors: list[str] = []
    warnings: list[str] = []
    if not snapshot.get("post_container_found"):
        errors.append("Не найден однозначный контейнер публикации по её ID.")
    if not raw_text:
        errors.append("Текст публикации не найден.")
    if not published_at:
        errors.append("Не удалось получить точную дату и время из tooltip.")
    if any(not item["image_urls"] for item in photos):
        warnings.append("Для части фотографий не удалось связать ID с прямым URL изображения.")
    if videos:
        warnings.append("Код встраивания видео сформирован как кандидат; его доступность отдельно не проверена.")

    return {
        "source": snapshot.get("source"),
        "post_id": snapshot.get("post_id"),
        "published_at": published_at,
        "published_date": published_date,
        "timezone": None,
        "title": title,
        "text": body,
        "hashtags": extract_hashtags(body, snapshot.get("hashtags")),
        "photos": photos,
        "videos": videos,
        "post_container_found": bool(snapshot.get("post_container_found")),
        "status": "success" if not errors else "partial",
        "errors": errors,
        "warnings": warnings,
        "diagnostics": {
            **snapshot.get("diagnostics", {}),
            **photo_diagnostics,
            "media_ids_found": len(media),
        },
    }


def run_self_tests() -> int:
    tests = [
        (
            "tooltip date with views",
            normalize_datetime("29 ноя 2026, 13:47\n309 просмотров")
            == "2026-11-29T13:47:00",
        ),
        (
            "tooltip date with year suffix",
            normalize_datetime("29 ноября 2026 г., 13:47")
            == "2026-11-29T13:47:00",
        ),
        (
            "wall post ID",
            parse_post_id("https://vk.ru/wall-158520732_22605")
            == "-158520732_22605",
        ),
        (
            "hashtags",
            extract_hashtags("Текст\n#ВолонтерскаяРота\n#Москва")
            == ["#ВолонтерскаяРота", "#Москва"],
        ),
        (
            "photo and video IDs",
            len(extract_media_ids([
                {"data-photo": "-158520732_457287476"},
                {"data-video": "-158520732_456243800"},
            ])) == 2,
        ),
    ]
    failed = 0
    for name, passed in tests:
        print(f"{'PASS' if passed else 'FAIL'}: {name}")
        failed += 0 if passed else 1
    print(f"\nSelf-test: {len(tests) - failed}/{len(tests)} passed.")
    return 0 if failed == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only VK post parser with media metadata and optional photo downloads."
    )
    parser.add_argument("post_url", nargs="?", default=DEFAULT_POST_URL)
    parser.add_argument("--profile-dir", type=Path, default=BASE / "browser-profile")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--media-dir", type=Path, default=None)
    parser.add_argument("--no-download-photos", action="store_true")
    parser.add_argument("--no-pause", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return run_self_tests()

    try:
        post_id = parse_post_id(args.post_url)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    profile_dir = args.profile_dir.resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    output_path = args.output.resolve()
    media_dir = (
        args.media_dir.resolve()
        if args.media_dir
        else BASE / "media" / post_id
    )

    result: dict[str, Any] = {
        "source": args.post_url,
        "post_id": post_id,
        "published_at": None,
        "published_date": None,
        "timezone": None,
        "title": None,
        "text": "",
        "hashtags": [],
        "photos": [],
        "videos": [],
        "post_container_found": False,
        "status": "failed",
        "errors": [],
        "warnings": [],
        "diagnostics": {},
    }

    context = None
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile_dir),
                headless=False,
                args=["--autoplay-policy=user-gesture-required"],
                viewport={"width": 1440, "height": 1000},
            )
            context.set_default_timeout(10000)
            page = context.pages[-1] if context.pages else context.new_page()
            page.route("**/*", block_media_request)

            try:
                page.goto(args.post_url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(1800)
                print(f"Открыта публикация: {args.post_url}")
                print("Если VK запросит авторизацию, войдите вручную в открывшемся браузере.")
                if not args.no_pause:
                    input("Проверьте, что публикация загрузилась, затем нажмите Enter здесь: ")

                snapshot = _post_snapshot(page, args.post_url, post_id)
                result = build_result(snapshot)

                if not args.no_download_photos and result.get("photos"):
                    result["photo_download"] = download_photo_files(
                        context, result["photos"], media_dir
                    )
                    if result["photo_download"]["failed_or_unavailable"]:
                        result["warnings"].append(
                            "Не все фотографии удалось скачать. Проверьте image_urls и photo_download."
                        )
                elif result.get("photos"):
                    result["photo_download"] = {"skipped": True}

            except Exception as exc:
                result["status"] = "failed"
                result["errors"].append(f"{type(exc).__name__}: {exc}")
                result["diagnostics"]["exception_type"] = type(exc).__name__
            finally:
                context.close()
                context = None

    except Exception as exc:
        result["status"] = "failed"
        result["errors"].append(f"{type(exc).__name__}: {exc}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"\nJSON сохранён: {output_path}")
    print(f"Статус: {result['status']}")
    print(f"Дата и время: {result.get('published_at') or 'не найдены'}")
    print(f"Фотографий: {len(result.get('photos', []))}")
    print(f"Видео: {len(result.get('videos', []))}")
    if result.get("photo_download"):
        print(f"Скачивание фото: {result['photo_download']}")
    if result.get("errors"):
        print("Ошибки:")
        for error in result["errors"]:
            print(f" - {error}")
    if result.get("warnings"):
        print("Предупреждения:")
        for warning in result["warnings"]:
            print(f" - {warning}")

    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
