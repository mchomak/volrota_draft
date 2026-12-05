"""Read-only extractor for one VK wall post."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright


BASE = Path(__file__).resolve().parent.parent
DEFAULT_POST_URL = "https://vk.ru/wall-158520732_22522"
OUTPUT = BASE / "vk_test_result_v3.json"
MONTHS = {
    "янв": 1,
    "фев": 2,
    "мар": 3,
    "апр": 4,
    "май": 5,
    "мая": 5,
    "июн": 6,
    "июл": 7,
    "авг": 8,
    "сен": 9,
    "окт": 10,
    "ноя": 11,
    "дек": 12,
}
DATE_RE = re.compile(
    r"(?P<day>\d{1,2})\s+(?P<month>янв\w*|фев\w*|мар\w*|апр\w*|май|мая|"
    r"июн\w*|июл\w*|авг\w*|сен\w*|окт\w*|ноя\w*|дек\w*)"
    r"\s+(?P<year>\d{4})(?:\s*[,в]?\s*(?P<hour>\d{1,2}):(?P<minute>\d{2}))?",
    re.IGNORECASE,
)
HASHTAG_RE = re.compile(r"#[\w]+", re.UNICODE)
MEDIA_RE = re.compile(r"\b(?P<type>video|photo)(?P<owner>-?\d+)_(?P<id>\d+)\b", re.I)


MEDIA_URL_RE = re.compile(r"\.(?:mp4|m3u8|m4s|ts|mpd)(?:$|[?#])", re.I)


def block_media_request(route: Any) -> None:
    """Block video/audio payloads while keeping the post DOM and images accessible."""
    request = route.request
    url = request.url.lower()
    is_video_player = "video_ext.php" in url
    is_media_payload = request.resource_type == "media" or bool(MEDIA_URL_RE.search(url))
    if is_video_player or is_media_payload:
        route.abort()
    else:
        route.continue_()



def parse_post_id(url: str) -> str:
    parsed = urlparse(url)
    match = re.search(r"/wall(-?\d+_\d+)(?:$|[/?#])", parsed.path)
    if not match:
        query_post = parse_qs(parsed.query).get("w", [""])[0]
        match = re.fullmatch(r"wall(-?\d+_\d+)", query_post)
    if not match:
        raise ValueError("URL must point to a VK wall post, for example /wall-123_456")
    return match.group(1)


def clean_text(raw: str) -> str:
    lines = [line.strip() for line in (raw or "").splitlines()]
    text = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def extract_title(raw: str) -> str | None:
    return next((line.strip() for line in (raw or "").splitlines() if line.strip()), None)


def extract_hashtags(raw: str, dom_hashtags: list[str] | None = None) -> list[str]:
    values = dom_hashtags if dom_hashtags else HASHTAG_RE.findall(raw or "")
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))


def normalize_datetime(value: str) -> str | None:
    match = DATE_RE.search(value or "")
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


def extract_media(attribute_sets: list[dict[str, str]]) -> list[dict[str, Any]]:
    media: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    for attrs in attribute_sets:
        candidates: list[tuple[str, int, int]] = []
        for name, value in attrs.items():
            # On the live post, data-video stores only "owner_id_media_id";
            # the attribute name carries the media type.
            kind = {"data-video": "video", "data-photo": "photo"}.get(name.lower())
            direct_id = re.fullmatch(r"(-?\d+)_(\d+)", value or "") if kind else None
            if direct_id:
                candidates.append((kind, int(direct_id.group(1)), int(direct_id.group(2))))
            for match in MEDIA_RE.finditer(value or ""):
                candidates.append(
                    (
                        match.group("type").lower(),
                        int(match.group("owner")),
                        int(match.group("id")),
                    )
                )
        for key in candidates:
            if key in seen:
                continue
            seen.add(key)
            media.append(
                {
                    "type": key[0],
                    "owner_id": key[1],
                    "media_id": key[2],
                    "order": len(media) + 1,
                }
            )
    return media


def build_result(snapshot: dict[str, Any]) -> dict[str, Any]:
    raw_text = clean_text(snapshot.get("text", ""))
    title = extract_title(raw_text)
    body = "\n".join(raw_text.splitlines()[1:]).strip() if title else ""
    date_candidates = snapshot.get("date_candidates", [])
    published_at = next(
        (normalized for candidate in date_candidates if (normalized := normalize_datetime(candidate))),
        None,
    )
    media = extract_media(snapshot.get("media_attributes", []))

    errors: list[str] = []
    if not snapshot.get("post_container_found"):
        errors.append("Не найден однозначный контейнер публикации по её ID.")
    if not raw_text:
        errors.append("Текст публикации не найден.")
    if not published_at:
        errors.append("Не удалось получить абсолютную дату и время публикации.")

    return {
        "source": snapshot.get("source"),
        "post_id": snapshot.get("post_id"),
        "published_at": published_at,
        "timezone": None,
        "title": title,
        "text": body,
        "hashtags": extract_hashtags(body, snapshot.get("hashtags")),
        "photos": [item for item in media if item["type"] == "photo"],
        "videos": [item for item in media if item["type"] == "video"],
        "post_container_found": bool(snapshot.get("post_container_found")),
        "status": "success" if not errors else "partial",
        "errors": errors,
        "diagnostics": snapshot.get("diagnostics", {}),
    }


def _post_snapshot(page: Any, source: str, post_id: str) -> dict[str, Any]:
    # VK repeats data-post-id on child nodes such as the author link and avatar.
    # The post test id identifies the actual card root on the observed DOM.
    post = page.locator(f'[data-testid="post"][data-post-id="{post_id}"]')
    count = post.count()
    if count != 1:
        return {
            "source": source,
            "post_id": post_id,
            "post_container_found": False,
            "diagnostics": {"post_id_match_count": count},
            "text": "",
            "date_candidates": [],
            "hashtags": [],
            "media_attributes": [],
        }
    post.wait_for(state="visible", timeout=20000)

    text_blocks = post.locator('[data-testid="showmoretext"]')
    texts = [clean_text(block.inner_text()) for block in text_blocks.all() if block.is_visible()]
    unique_texts = list(dict.fromkeys(text for text in texts if text))
    text = unique_texts[0] if len(unique_texts) == 1 else ""

    date_links = post.locator('a[data-testid="post_date_block_preview"]')
    links = date_links.all()
    if not links:
        links = post.locator("a[href]").all()
    date_candidates: list[str] = []
    for link in links:
        href = link.get_attribute("href") or ""
        if f"wall{post_id}" not in href:
            continue
        try:
            link.hover(timeout=3000)
            page.wait_for_timeout(500)
        except Exception:
            pass
        date_candidates.extend(
            link.evaluate(
                """a => {
                    const values = [a.innerText, a.title, a.getAttribute('aria-label')];
                    for (const id of (a.getAttribute('aria-describedby') || '').split(/\\s+/)) {
                        if (id) values.push(document.getElementById(id)?.innerText || '');
                    }
                    return values.filter(Boolean);
                }"""
            )
        )
        break

    hashtags = [
        node.inner_text().strip()
        for node in post.locator('[data-testid="post-text-hashtag"]').all()
        if node.is_visible()
    ]
    attributes = post.evaluate(
        """root => [...root.querySelectorAll('*')].map(node =>
            Object.fromEntries([...node.attributes]
                .filter(attr => attr.name === 'href' || attr.name === 'src' || attr.name.startsWith('data-'))
                .map(attr => [attr.name, attr.value])))"""
    )
    selector_counts = {
        selector: post.locator(selector).count()
        for selector in (
            '[data-testid="showmoretext"]',
            '.wall_post_text',
            '[data-testid="post-text"]',
            '[data-testid="post_date_block_preview"]',
            '[data-video]',
        )
    }
    diagnostics = {
        "post_id_match_count": count,
        "data_post_id_attribute_match_count": page.locator(
            f'[data-post-id="{post_id}"]'
        ).count(),
        "post_root_id": post.get_attribute("id"),
        "post_root_testid": post.get_attribute("data-testid"),
        "selector_counts_within_post": selector_counts,
        "date_candidate_count": len(date_candidates),
        "text_block_count": len(texts),
    }
    return {
        "source": source,
        "post_id": post_id,
        "post_container_found": True,
        "text": text,
        "date_candidates": date_candidates,
        "hashtags": hashtags,
        "media_attributes": attributes,
        "diagnostics": diagnostics,
    }


def collect_post(page: Any, source: str, post_id: str) -> dict[str, Any]:
    return build_result(_post_snapshot(page, source, post_id))


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only extraction of one VK post")
    parser.add_argument("post_url", nargs="?", default=DEFAULT_POST_URL)
    parser.add_argument("--profile-dir", type=Path, default=BASE / "browser-profile")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    post_id = parse_post_id(args.post_url)
    if not args.profile_dir.is_dir():
        print(f"Профиль Chromium не найден: {args.profile_dir}. Новый профиль не создавался.", file=sys.stderr)
        return 2

    result: dict[str, Any]
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(args.profile_dir),
            headless=False,
            args=["--autoplay-policy=user-gesture-required"],
        )
        try:
            page = context.pages[-1] if context.pages else context.new_page()

            # Keep the post DOM available while blocking video player and media payloads.
            page.route("**/*", block_media_request)

            page.goto(args.post_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(1500)
            print(f"Открыта публикация {args.post_url}. Если требуется вход, выполните его в браузере.")
            input("Когда публикация будет доступна, нажмите Enter здесь: ")
            result = collect_post(page, args.post_url, post_id)
        finally:
            context.close()

    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Результат сохранён: {args.output}")
    print(f"Статус: {result['status']}; дата: {result['published_at'] or 'не найдена'}")
    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
