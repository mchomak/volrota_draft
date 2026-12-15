"""Read one VK post and diagnose its video.get metadata through a loopback proxy.

Output is restricted to numeric status, structural URL metadata, and safe flags.
Video access keys are held only in memory and sent only to the loopback proxy.
"""
import argparse
import json
import re
import sys
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError

from volrota_sync.adapters.vk import VKAdapter
from scripts.vk_absent_details import (
    DEFAULT_MAX_CALLS, DEFAULT_MONTHLY_LEDGER_LIMIT, FileBudgetLedger,
    IDENTITY, PLACEHOLDER,
)

OWNER = -158520732
KEY_PATTERN = re.compile(r"[A-Za-z0-9]{1,64}\Z")
RESTRICTION_FLAGS = (
    "is_private", "content_restricted", "processing", "converting", "platform",
    "live", "upcoming",
)


class DiagnosticProxy:
    """Strict adapter transport that forwards only bounded detail methods."""

    def __init__(self, endpoint, transport):
        from scripts.vk_absent_details import ProxyTransport
        self.proxy = ProxyTransport(endpoint, transport=transport)
        self.statuses = []
        self.error_codes = []

    def __call__(self, request, timeout=20):
        try:
            response = self.proxy(request, timeout=timeout)
        except HTTPError as exc:
            self.statuses.append(exc.code if type(exc.code) is int else None)
            self.error_codes.append(None)
            raise
        status = getattr(response, "status", None)
        if type(status) is not int:
            getcode = getattr(response, "getcode", None)
            status = getcode() if callable(getcode) else None
        self.statuses.append(status if type(status) is int else None)
        # Inspect the response while it is still consumed by VKAdapter; retain only a code.
        try:
            payload = json.loads(response.read(2_000_001))
            error = payload.get("error") if isinstance(payload, dict) else None
            code = error.get("error_code") if isinstance(error, dict) else None
            self.error_codes.append(code if type(code) is int else None)
            response.read = lambda _limit: json.dumps(payload).encode("utf-8")
        except Exception:
            self.error_codes.append(None)
            raise
        return response


def _safe_player(player, owner_id, media_id):
    if not isinstance(player, str):
        return None
    try:
        parts = urlsplit(player)
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return {"scheme": None, "host": None, "path": None, "query_names": [],
                "identity_matches": False}
    oid, ids = query.get("oid", []), query.get("id", [])
    return {
        "scheme": parts.scheme or None,
        "host": parts.hostname,
        "path": parts.path or None,
        "query_names": list(query),
        "identity_matches": oid == [str(owner_id)] and ids == [str(media_id)],
    }


def _flags(video):
    return {name: video[name] for name in RESTRICTION_FLAGS
            if type(video.get(name)) in (bool, int, float)}


def _restriction_class(flags):
    if flags.get("is_private"):
        return "private"
    if flags.get("content_restricted"):
        return "content_restricted"
    for name in ("processing", "converting", "live", "upcoming", "platform"):
        if flags.get(name):
            return name
    return "none_reported"


def run(endpoint, post_id, reserve_call, transport=None, max_calls=DEFAULT_MAX_CALLS):
    if type(max_calls) is not int or max_calls < 1:
        raise ValueError("max calls must be a positive integer")
    if not isinstance(post_id, str) or not IDENTITY.fullmatch(post_id):
        raise ValueError("post id must use the configured VK owner and a positive id")
    if int(post_id.split("_", 1)[0]) != OWNER:
        raise ValueError("post owner outside diagnostic policy")

    from urllib.request import urlopen
    proxy = DiagnosticProxy(endpoint, transport or urlopen)
    attempts = 0

    def reserve(method):
        nonlocal attempts
        if attempts >= max_calls:
            raise RuntimeError("diagnostic call limit reached")
        reserve_call(method)
        attempts += 1

    adapter = VKAdapter(owner=OWNER, service_key=PLACEHOLDER,
                        http_transport=proxy, reserve_call=reserve)
    try:
        response = adapter._api_call("wall.getById", posts=post_id, copy_history_depth=0)
    except Exception:
        response = None
    entries = response.get("items") if isinstance(response, dict) else None
    raw = next((item for item in entries if isinstance(item, dict)
                and item.get("owner_id") == OWNER
                and str(item.get("id")) == post_id.rsplit("_", 1)[1]), None) if isinstance(entries, list) else None
    if raw is None:
        return {"vk_error_code": next((x for x in reversed(proxy.error_codes) if x is not None), None),
                "http_status": next((x for x in reversed(proxy.statuses) if x is not None), None),
                "video_count": 0, "videos": [], "attempts": attempts}

    videos = []
    for attachment in raw.get("attachments", []) if isinstance(raw.get("attachments"), list) else []:
        if not isinstance(attachment, dict) or attachment.get("type") != "video":
            continue
        medium = attachment.get("video")
        if not isinstance(medium, dict):
            continue
        oid, mid = medium.get("owner_id"), medium.get("id")
        if type(oid) is not int or oid != OWNER or type(mid) is not int or mid <= 0:
            continue
        flags = _flags(medium)
        raw_player = medium.get("player")
        key = medium.get("access_key")
        key_summary = None
        if key is not None and (not isinstance(key, str) or not KEY_PATTERN.fullmatch(key)):
            # Do not expose key characters individually or the key itself.
            chars = set(key) if isinstance(key, str) else set()
            classes = "+".join(name for name, test in (
                ("alpha", lambda c: c.isalpha()), ("digit", lambda c: c.isdigit()),
                ("other", lambda c: not c.isalnum()),
            ) if any(test(c) for c in chars)) or "non_string"
            key_summary = {"allowlist": "rejected", "character_classes": classes,
                           "length": len(key) if isinstance(key, str) else None}
            video_response = None
        else:
            video_id = f"{oid}_{mid}" + (f"_{key}" if isinstance(key, str) else "")
            try:
                result = adapter._api_call("video.get", videos=video_id)
            except Exception:
                result = None
            returned = result.get("items") if isinstance(result, dict) else None
            video_response = next((item for item in returned if isinstance(item, dict)
                                   and item.get("owner_id") == oid and item.get("id") == mid), None) \
                if isinstance(returned, list) else None
        player = video_response.get("player") if isinstance(video_response, dict) else None
        videos.append({
            "oid_matches": isinstance(video_response, dict) and video_response.get("owner_id") == oid,
            "id_matches": isinstance(video_response, dict) and video_response.get("id") == mid,
            "raw_player_present": isinstance(raw_player, str),
            "raw_player": _safe_player(raw_player, oid, mid) if isinstance(raw_player, str) else None,
            "player_present": isinstance(player, str),
            "player": _safe_player(player, oid, mid) if isinstance(player, str) else None,
            "restriction_flags": flags,
            "restriction_class": _restriction_class(flags),
            "access_key": key_summary,
        })
    return {
        "vk_error_code": next((x for x in reversed(proxy.error_codes) if x is not None), None),
        "http_status": next((x for x in reversed(proxy.statuses) if x is not None), None),
        "video_count": len(videos), "videos": videos, "attempts": attempts,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True, help="loopback credential proxy origin")
    parser.add_argument("--post-id", required=True, help="one VK post identity, e.g. -158520732_123")
    parser.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS)
    parser.add_argument("--experimental-isolated-budget", action="store_true")
    parser.add_argument("--budget-ledger", required=True, help="isolated monthly ledger outside repository")
    parser.add_argument("--budget-limit", type=int, default=DEFAULT_MONTHLY_LEDGER_LIMIT)
    args = parser.parse_args(argv)
    if not args.experimental_isolated_budget:
        parser.error("--experimental-isolated-budget is required for the isolated ledger")
    ledger = FileBudgetLedger(args.budget_ledger, limit=args.budget_limit)
    report = run(args.endpoint, args.post_id, ledger.reserve, max_calls=args.max_calls)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print("video diagnostic failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
