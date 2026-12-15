"""Read-only wall.get surface scan through a caller supplied endpoint.

The endpoint is expected to be a local credential-holding proxy. This client
never reads environment files and never sends a VK credential. Output contains
only wall identifiers and non-sensitive post metadata.
"""
import argparse
import json
import os
from pathlib import Path
import sys
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit, parse_qs
from urllib.request import Request, urlopen

OWNER = -158520732
TARGET = f"{OWNER}_22540"
START = datetime(2026, 11, 3, 21, 0, tzinfo=timezone.utc)


def validate_endpoint(endpoint):
    """Accept only an unadorned HTTP URL to a literal local loopback host."""
    if not isinstance(endpoint, str):
        raise ValueError("endpoint must be a loopback HTTP URL")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise ValueError("endpoint must be a loopback HTTP URL") from None
    if (parsed.scheme.lower() != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment or port is None
            or not 1 <= port <= 65535 or "@" in parsed.netloc):
        raise ValueError("endpoint must be a loopback HTTP URL with a valid port and no extra components")
    return endpoint


class ProxyTransport:
    """Allow only adapter wall.get scan requests; proxy injects local VK key."""
    def __init__(self, endpoint, transport=urlopen):
        self.endpoint, self.transport, self.calls = validate_endpoint(endpoint), transport, 0

    def __call__(self, request, timeout=20):
        fields = parse_qs(request.data.decode(), keep_blank_values=True)
        if not request.full_url.endswith("/wall.get"):
            raise ValueError("only wall.get is allowed")
        allowed = {"owner_id", "count", "offset", "filter", "extended", "v", "access_token"}
        if set(fields) - allowed or fields.get("owner_id") != [str(OWNER)] or fields.get("filter") != ["owner"]:
            raise ValueError("proxy request outside scan policy")
        if fields.get("count") != ["100"] or fields.get("extended") != ["0"]:
            raise ValueError("proxy request outside scan policy")
        fields.pop("access_token", None)
        body = urlencode([(k, v) for k, values in fields.items() for v in values]).encode()
        target = Request(self.endpoint + "/wall.get", data=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.calls += 1
        return self.transport(target, timeout=timeout)


def _safe_surface(adapter, confirmed_posts, anchor_id=22540):
    rows = []
    # raw_posts includes every item on fetched 100-item pages. Persist only
    # identities accepted into the completed, bounded ScanResult.
    for key in confirmed_posts:
        item = adapter.raw_posts.get(key)
        if not isinstance(item, dict):
            raise RuntimeError("confirmed post surface missing; refusing output")
        post_id = int(key.rsplit("_", 1)[1])
        anchor = adapter.raw_posts.get(f"vk:{OWNER}_{anchor_id}")
        if not isinstance(anchor, dict) or type(anchor.get("date")) is not int:
            raise RuntimeError("anchor timestamp unavailable; refusing output")
        # VK wall order is descending timestamp then descending post ID.
        # Pinned entries are service observations and cannot define this boundary.
        if item.get("is_pinned") or (item.get("date", 0), post_id) < (anchor["date"], anchor_id):
            continue
        attachments = []
        for a in item.get("attachments", []):
            if not isinstance(a, dict):
                attachments.append({"type": "unknown"}); continue
            kind = a.get("type", "unknown")
            obj = a.get(kind, {}) if isinstance(a.get(kind), dict) else {}
            meta = {k: v for k, v in obj.items() if k not in {"url", "player", "access_key", "key"}
                    and not isinstance(v, (dict, list))}
            attachments.append({"type": kind, "metadata": meta})
        rows.append({"id": key, "date": item.get("date"), "text": item.get("text", ""),
                     "is_pinned": bool(item.get("is_pinned")), "has_repost": bool(item.get("copy_history")),
                     "attachments": attachments})
    return rows


def run_adapter(endpoint, output, transport=urlopen):
    from volrota_sync.adapters.vk import VKAdapter
    proxy = ProxyTransport(endpoint, transport)
    diagnostics = []
    adapter = VKAdapter(owner=OWNER, service_key="proxy-credential-placeholder", http_transport=proxy,
                        scan_diagnostic=diagnostics.append)
    adapter.scan_anchor = "vk:" + TARGET
    result = adapter.scan(START, datetime.now(timezone.utc))
    if not result.complete or result.reached_anchor != adapter.scan_anchor:
        # Deliberately limited diagnostic: no post content, URLs, request data, or credentials.
        print(json.dumps({"stop_status": result.stop_status,
                          "reason": result.reason,
                          "api_calls": adapter.api_calls,
                          "post_count": len(result.posts),
                          "anchor_observed": result.reached_anchor == adapter.scan_anchor,
                          "diagnostics": diagnostics}),
              file=sys.stderr)
        raise RuntimeError("anchor not reached or scan incomplete; refusing output")
    target_date = adapter.raw_posts.get(adapter.scan_anchor, {}).get("date")
    if not target_date:
        raise RuntimeError("anchor date unavailable; refusing output")
    surface = _safe_surface(adapter, result.posts)
    if not any(row["id"] == adapter.scan_anchor for row in surface):
        raise RuntimeError("anchor excluded from confirmed surface; refusing output")
    data = {"complete": True, "target_id": TARGET, "target_date": target_date,
            "api_calls": adapter.api_calls, "post_count": len(surface), "posts": surface}
    _write_private(output, data)
    return {k: v for k, v in data.items() if k != "posts"}


def scan(endpoint, output, transport=urlopen, page_size=100, max_pages=1000):
    endpoint = validate_endpoint(endpoint)
    pages = []
    for page in range(max_pages):
        params = {"owner_id": OWNER, "count": page_size, "offset": page * page_size,
                  "filter": "owner", "v": "5.199"}
        req = Request(endpoint.rstrip("/") + "/wall.get", data=urlencode(params).encode(),
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        with transport(req, timeout=30) as response:
            payload = json.loads(response.read())
        # Proxy contract mirrors VK response envelope; errors are never copied to output.
        if "error" in payload:
            raise RuntimeError("VK wall.get failed")
        body = payload.get("response", payload)
        items = body.get("items", [])
        pages.append(items)
        # Re-read every observed page to detect concurrent wall changes.
        if page:
            for verify_page, original in enumerate(pages):
                check = dict(params, offset=verify_page * page_size)
                check_req = Request(endpoint.rstrip("/") + "/wall.get", data=urlencode(check).encode(),
                                    headers={"Content-Type": "application/x-www-form-urlencoded"})
                with transport(check_req, timeout=30) as response:
                    verified = json.loads(response.read()).get("response", {}).get("items", [])
                if _fingerprint(original) != _fingerprint(verified):
                    raise RuntimeError("wall changed during scan; refusing incomplete snapshot")
        posts = []
        found = False
        for observed_page in pages:
          for item in observed_page:
            ident = f"{item.get('owner_id')}_{item.get('id')}"
            if item.get("owner_id") != OWNER or not isinstance(item.get("id"), int):
                raise ValueError("unexpected wall item")
            attachments = []
            for a in item.get("attachments", []):
                if not isinstance(a, dict):
                    attachments.append({"type": "unknown"}); continue
                kind = a.get("type", "unknown")
                obj = a.get(kind, {}) if isinstance(a.get(kind), dict) else {}
                safe = {k: v for k, v in obj.items() if k not in {"url", "player", "access_key", "key"}
                        and not isinstance(v, (dict, list))}
                attachments.append({"type": kind, "metadata": safe})
            posts.append({"id": ident, "date": item.get("date"), "text": item.get("text", ""),
                          "is_pinned": bool(item.get("is_pinned")),
                          "attachments": attachments,
                          "has_repost": bool(item.get("copy_history"))})
            if ident == TARGET:
                if item.get("is_pinned"):
                    raise RuntimeError("target boundary is pinned; refusing ambiguous scan")
                found = True
                target_date = item.get("date")
                break
          if found: break
        if found:
            result = {"complete": True, "target_id": TARGET, "target_date": target_date,
                      "post_count": len(posts), "posts": posts}
            _write_private(output, result)
            return result
        if not items or len(items) < page_size:
            break
    raise RuntimeError("target boundary not reached; no complete snapshot written")


def _fingerprint(items):
    return [(x.get("owner_id"), x.get("id"), x.get("date"), x.get("text"),
             bool(x.get("is_pinned")), x.get("attachments"), bool(x.get("copy_history"))) for x in items]


def _write_private(path, value):
    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--endpoint", required=True, help="local credential proxy URL")
    p.add_argument("--output", required=True, type=Path, help="protected JSON destination outside Git")
    args = p.parse_args(argv)
    try:
        validate_endpoint(args.endpoint)
    except ValueError as exc:
        p.error(str(exc))
    result = run_adapter(args.endpoint, args.output)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"scan failed: {exc}", file=sys.stderr)
        sys.exit(1)
