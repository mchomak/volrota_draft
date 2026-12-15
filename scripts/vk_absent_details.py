"""Read VK details for WP audit candidates through a loopback proxy.

This command never accesses WordPress, reads environment files, or prints source
content and media URLs. Its protected JSON output may contain private media URLs.
"""
import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

from volrota_sync.adapters.vk import VKAdapter

OWNER = -158520732
IDENTITY = re.compile(r"-158520732_[1-9][0-9]*\Z")
VIDEO_ID = re.compile(r"-?[1-9][0-9]*_[1-9][0-9]*\Z")
VIDEO_ID_WITH_KEY = re.compile(r"-?[1-9][0-9]*_[1-9][0-9]*_[A-Za-z0-9]{1,64}\Z")
PLACEHOLDER = "proxy-credential-placeholder"
API_VERSION = "5.199"
DEFAULT_MAX_CALLS = 250
DEFAULT_MAX_POSTS = 103
DEFAULT_MONTHLY_LEDGER_LIMIT = 250
MAX_UNRESOLVED_VIDEO_BATCH = 10
PRIVATE_FLAGS = ("is_private", "content_restricted")
VOLATILE_ATTACHMENT_METADATA = frozenset(("track_code", "views", "local_views"))
AUDIT_GROUPS = ("unmatched", "uncertain", "published", "draft", "other_status")
EXCLUDED_GROUPS = frozenset(("published", "draft", "other_status"))


class ProxyTransport:
    """Forward only exact detail methods to a loopback credential proxy."""

    def __init__(self, endpoint, transport=urlopen):
        parts = urlsplit(endpoint)
        try:
            address = parts.hostname
            loopback = address in ("localhost", "127.0.0.1", "::1")
        except ValueError:
            loopback = False
        if (parts.scheme != "http" or not loopback or not parts.port or parts.username
                or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment):
            raise ValueError("endpoint must be a loopback HTTP proxy origin")
        self.endpoint = f"http://{parts.netloc}"
        self.transport = transport
        self.calls_by_method = {"wall.getById": 0, "video.get": 0}

    def __call__(self, request, timeout=20):
        parts = urlsplit(request.full_url)
        method = parts.path.rsplit("/", 1)[-1]
        if (parts.scheme != "https" or parts.netloc != "api.vk.com" or parts.query
                or method not in self.calls_by_method):
            raise ValueError("VK method outside detail proxy policy")
        fields = parse_qs((request.data or b"").decode("ascii"), strict_parsing=True)
        if any(len(values) != 1 for values in fields.values()):
            raise ValueError("ambiguous proxy request")
        common = {"v", "access_token"}
        if fields.get("v") != [API_VERSION] or fields.get("access_token") != [PLACEHOLDER]:
            raise ValueError("unexpected proxy credentials or API version")
        if method == "wall.getById":
            posts = fields.get("posts", [""])[0].split(",")
            if (set(fields) != common | {"posts", "copy_history_depth"}
                    or fields.get("copy_history_depth") != ["0"]
                    or not 1 <= len(posts) <= MAX_UNRESOLVED_VIDEO_BATCH
                    or len(set(posts)) != len(posts)
                    or any(not IDENTITY.fullmatch(post) for post in posts)):
                raise ValueError("post lookup outside detail proxy policy")
        else:
            video_id = fields.get("videos", [""])[0]
            if (set(fields) != common | {"videos"}
                    or not (VIDEO_ID.fullmatch(video_id) or VIDEO_ID_WITH_KEY.fullmatch(video_id))):
                raise ValueError("video lookup outside detail proxy policy")
        body = urlencode([(key, values[0]) for key, values in fields.items() if key != "access_token"]).encode("ascii")
        target = Request(self.endpoint + "/" + method, data=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.calls_by_method[method] += 1
        return self.transport(target, timeout=timeout)


def _normalize_identity(value, field):
    if not isinstance(value, str):
        raise ValueError(f"invalid {field} identity")
    raw = value[3:] if value.startswith("vk:") else value
    if not IDENTITY.fullmatch(raw):
        raise ValueError(f"invalid {field} owner or identity")
    return raw


def _read_inputs(surface_path, audit_path):
    surface_bytes = Path(surface_path).read_bytes()
    surface = json.loads(surface_bytes)
    audit_bytes = Path(audit_path).read_bytes()
    audit = json.loads(audit_bytes)
    if (not isinstance(surface, dict) or surface.get("complete") is not True
            or not isinstance(surface.get("posts"), list)):
        raise ValueError("incomplete surface snapshot")
    rows = surface["posts"]
    if type(surface.get("post_count")) is not int or surface["post_count"] != len(rows):
        raise ValueError("surface snapshot count mismatch")
    target_id = _normalize_identity(surface.get("target_id"), "surface anchor")
    target_date = surface.get("target_date")
    if type(target_date) is not int or target_date <= 0:
        raise ValueError("invalid surface anchor date")

    surface_rows, order = {}, []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid surface row")
        identity = _normalize_identity(row.get("id"), "surface")
        if identity in surface_rows:
            raise ValueError("duplicate surface identity")
        if (type(row.get("date")) is not int or row["date"] <= 0
                or not isinstance(row.get("text"), str)
                or not isinstance(row.get("attachments"), list)):
            raise ValueError("incomplete surface row")
        surface_rows[identity] = row
        order.append(identity)
    if target_id not in surface_rows or surface_rows[target_id]["date"] != target_date:
        raise ValueError("surface anchor mismatch")

    digest = hashlib.sha256(surface_bytes).hexdigest()
    if (not isinstance(audit, dict) or audit.get("complete") is not True
            or audit.get("snapshot_sha256") != digest
            or type(audit.get("snapshot_count")) is not int
            or audit["snapshot_count"] != len(surface_rows)
            or _normalize_identity(audit.get("target_id"), "audit anchor") != target_id
            or type(audit.get("target_date")) is not int
            or audit["target_date"] != target_date):
        raise ValueError("audit snapshot manifest mismatch")

    categories = {}
    groups_by_id = {identity: set() for identity in surface_rows}
    for group in AUDIT_GROUPS:
        entries = audit.get(group)
        if not isinstance(entries, list):
            raise ValueError("incomplete audit classification")
        members = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("invalid audit classification row")
            identity = _normalize_identity(entry.get("vk_id"), "audit")
            if identity not in surface_rows:
                raise ValueError("audit identity outside surface snapshot")
            if identity in members:
                raise ValueError("duplicate identity within audit category")
            members.add(identity)
            groups_by_id[identity].add(group)
        categories[group] = members
    if any(not groups for groups in groups_by_id.values()):
        raise ValueError("audit classifications do not cover snapshot")

    candidates, classification = [], []
    conflicted_excluded = 0
    for identity in order:
        groups = [group for group in AUDIT_GROUPS if group in groups_by_id[identity]]
        wants_details = bool(set(groups) & {"unmatched", "uncertain"})
        has_existing_wp_identity = bool(set(groups) & EXCLUDED_GROUPS)
        if wants_details and has_existing_wp_identity:
            decision = "excluded_conflict"
            conflicted_excluded += 1
        elif has_existing_wp_identity:
            decision = "excluded"
        elif wants_details:
            decision = "candidate"
            source_group = "uncertain" if "uncertain" in groups else "unmatched"
            candidates.append({"vk_id": identity, "source_group": source_group,
                               "classification_groups": groups, "surface": surface_rows[identity]})
        else:
            raise ValueError("audit classification has no supported group")
        classification.append({"vk_id": identity, "groups": groups, "decision": decision})
    if len(candidates) > DEFAULT_MAX_POSTS:
        raise ValueError("candidate post limit exceeded")
    surface_calls = surface.get("api_calls")
    if type(surface_calls) is not int or surface_calls < 0:
        raise ValueError("invalid surface API call count")
    return candidates, classification, {
        "snapshot_sha256": digest, "audit_sha256": hashlib.sha256(audit_bytes).hexdigest(),
        "target_id": target_id, "target_date": target_date,
        "snapshot_count": len(surface_rows), "surface_api_calls": surface_calls,
        "unmatched_candidates": sum(c["source_group"] == "unmatched" for c in candidates),
        "uncertain_candidates": sum(c["source_group"] == "uncertain" for c in candidates),
        "conflicted_excluded": conflicted_excluded,
    }


def _private_attachment(medium):
    return any(medium.get(flag) for flag in PRIVATE_FLAGS)


def _attachment_details(item):
    rows = []
    private_count = 0
    for position, attachment in enumerate(item.get("attachments", []), 1):
        if not isinstance(attachment, dict):
            rows.append({"order": position, "type": "unknown", "metadata": {}})
            continue
        kind = attachment.get("type")
        medium = attachment.get(kind) if isinstance(kind, str) else None
        medium = medium if isinstance(medium, dict) else {}
        is_private = _private_attachment(medium)
        private_count += int(is_private)
        metadata = {key: value for key, value in medium.items()
                    if key not in {"access_key", "key", "url", "player", "sizes"}
                    and not isinstance(value, (dict, list))}
        if kind == "photo" and not is_private:
            sizes = medium.get("sizes")
            if isinstance(sizes, list):
                metadata["sizes"] = [
                    {key: size[key] for key in ("type", "width", "height", "url") if key in size}
                    for size in sizes if isinstance(size, dict)
                    and all(key not in size or isinstance(size[key], (str, int)) for key in ("type", "width", "height", "url"))
                ]
        rows.append({"order": position, "type": kind if isinstance(kind, str) else "unknown",
                     "private": is_private, "metadata": metadata})
    return rows, private_count


def _source_changed_fields(surface_row, raw):
    changed = []
    if raw.get("date") != surface_row.get("date"):
        changed.append("date")
    if raw.get("text") != surface_row.get("text"):
        changed.append("text")
    if bool(raw.get("is_pinned")) != bool(surface_row.get("is_pinned")):
        changed.append("is_pinned")
    if bool(raw.get("copy_history")) != bool(surface_row.get("has_repost")):
        changed.append("has_repost")

    expected_attachments = surface_row.get("attachments")
    actual_attachments = raw.get("attachments")
    attachments_changed = (not isinstance(expected_attachments, list)
                           or not isinstance(actual_attachments, list)
                           or len(expected_attachments) != len(actual_attachments))
    if not attachments_changed:
        for expected, actual in zip(expected_attachments, actual_attachments):
            if not isinstance(expected, dict) or not isinstance(actual, dict):
                attachments_changed = True
                break
            kind = expected.get("type")
            if kind != actual.get("type"):
                attachments_changed = True
                break
            expected_metadata = expected.get("metadata", {})
            medium = actual.get(kind)
            if not isinstance(expected_metadata, dict) or not isinstance(medium, dict):
                attachments_changed = True
                break
            if any(medium.get(key) != value for key, value in expected_metadata.items()
                   if key not in VOLATILE_ATTACHMENT_METADATA):
                attachments_changed = True
                break
    if attachments_changed:
        changed.append("attachments")
    return changed


def _saved_attachments_match_surface(surface_row, saved_attachments):
    expected = surface_row.get("attachments") if isinstance(surface_row, dict) else None
    if not isinstance(expected, list) or not isinstance(saved_attachments, list) or len(expected) != len(saved_attachments):
        return False
    ignored = VOLATILE_ATTACHMENT_METADATA | {"sizes"}
    for position, (surface_item, detail_item) in enumerate(zip(expected, saved_attachments), 1):
        if (not isinstance(surface_item, dict) or not isinstance(detail_item, dict)
                or detail_item.get("order") != position
                or surface_item.get("type") != detail_item.get("type")):
            return False
        expected_meta = surface_item.get("metadata", {})
        detail_meta = detail_item.get("metadata", {})
        if not isinstance(expected_meta, dict) or not isinstance(detail_meta, dict):
            return False
        expected_stable = {key: value for key, value in expected_meta.items() if key not in ignored}
        detail_stable = {key: value for key, value in detail_meta.items() if key not in ignored}
        if expected_stable != detail_stable:
            return False
    return True


def _read_only_video_embed(adapter, owner_id, media_id, access_key):
    """Fetch one access-key video for review without changing production adapter behavior."""
    if (type(owner_id) is not int or type(media_id) is not int or media_id <= 0
            or access_key is not None and
            (not isinstance(access_key, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", access_key))):
        return None
    video_id = f"{owner_id}_{media_id}" + (f"_{access_key}" if access_key is not None else "")
    result = adapter._api_call("video.get", videos=video_id)
    entries = result.get("items") if isinstance(result, dict) else None
    if not isinstance(entries, list):
        return None
    entry = next((row for row in entries if isinstance(row, dict)
                  and row.get("owner_id") == owner_id and row.get("id") == media_id), None)
    player = entry.get("player") if entry else None
    if not isinstance(player, str):
        return None
    try:
        parts = urlsplit(player)
        params = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    allowed_hosts = {"vk.com", "vk.ru", "www.vk.com", "www.vk.ru", "vkvideo.ru"}
    if (parts.scheme != "https" or parts.hostname not in allowed_hosts or parts.username or parts.password
            or parts.port not in (None, 443) or parts.path != "/video_ext.php" or parts.fragment
            or set(params) - {"oid", "id", "autoplay", "hash", "__ref"}
            or params.get("oid") != [str(owner_id)] or params.get("id") != [str(media_id)]
            or len(params.get("hash", [])) > 1 or len(params.get("autoplay", [])) > 1
            or params.get("autoplay", ["0"])[0] not in ("0", "1")):
        return None
    sanitized_params = [("oid", str(owner_id)), ("id", str(media_id))]
    if params.get("hash"):
        sanitized_params.append(("hash", params["hash"][0]))
    sanitized_params.append(("autoplay", "0"))
    safe_url = f"https://{parts.hostname}/video_ext.php?{urlencode(sanitized_params)}"
    return {"embed_url": safe_url, "iframe_html":
            f'<iframe src="{html.escape(safe_url, quote=True)}" frameborder="0" allow="autoplay; encrypted-media" allowfullscreen></iframe>'}


def _access_key_video_embeds(adapter, raw):
    embeds = {}
    for attachment in raw.get("attachments", []) if isinstance(raw, dict) else []:
        if not isinstance(attachment, dict) or attachment.get("type") != "video":
            continue
        video = attachment.get("video")
        if not isinstance(video, dict) or not video.get("access_key"):
            continue
        owner_id, media_id = video.get("owner_id"), video.get("id")
        embed = _read_only_video_embed(adapter, owner_id, media_id, video["access_key"])
        if embed:
            embeds[(owner_id, media_id)] = embed
    return embeds


def _private_output_path(path):
    target = Path(path).expanduser().resolve()
    repo = Path(__file__).resolve().parents[1]
    try:
        target.relative_to(repo)
    except ValueError:
        return target
    raise ValueError("protected output must be outside the repository")


class FileBudgetLedger:
    """Persistent monthly ledger for an explicitly isolated experiment only.

    The exclusive lock is fail-closed. A crash may leave a stale lock, which
    requires operator review and manual removal before another reservation.
    """

    def __init__(self, path, limit=DEFAULT_MONTHLY_LEDGER_LIMIT, now=None):
        if type(limit) is not int or limit < 1:
            raise ValueError("budget limit must be a positive integer")
        self.path = _private_output_path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.limit = limit
        self.now = now or (lambda: datetime.now(timezone.utc))

    def reserve(self, method):
        if method not in ("wall.getById", "video.get"):
            raise ValueError("budget reservation method outside detail policy")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            lock_fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise RuntimeError("budget ledger is locked; refusing API call") from None
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(lock_fd, 0o600)
            os.write(lock_fd, str(os.getpid()).encode("ascii"))
            os.fsync(lock_fd)
        finally:
            os.close(lock_fd)
        temp_path = None
        try:
            stamp = self.now()
            if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
                raise ValueError("budget clock must return an aware datetime")
            month = stamp.astimezone(timezone.utc).strftime("%Y-%m")
            if self.path.exists():
                try:
                    ledger = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    raise ValueError("invalid budget ledger") from None
                months = ledger.get("months") if isinstance(ledger, dict) else None
                if (not isinstance(ledger, dict) or ledger.get("version") != 1
                        or not isinstance(months, dict)):
                    raise ValueError("invalid budget ledger")
                for key, record in months.items():
                    if (not isinstance(key, str) or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", key)
                            or not isinstance(record, dict) or set(record) != {"count", "limit"}
                            or type(record["count"]) is not int or record["count"] < 0
                            or type(record["limit"]) is not int or record["limit"] < 1
                            or record["count"] > record["limit"]):
                        raise ValueError("invalid budget ledger")
                months = dict(months)
            else:
                months = {}
            record = months.get(month)
            if record and record["limit"] != self.limit:
                raise ValueError("budget limit mismatch for current month")
            current = record["count"] if record else 0
            if current >= self.limit:
                raise RuntimeError("monthly isolated VK budget exhausted")
            months[month] = {"count": current + 1, "limit": self.limit}
            data = {"version": 1, "months": months}
            fd, temp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp",
                                             dir=str(self.path.parent))
            temp_path = Path(temp_name)
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except FileNotFoundError:
                    pass
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass


def _write_private(path, value):
    path = _private_output_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        temp_path = None
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def _checkpoint(output, manifest, audit_sha256, classification, candidates):
    candidate_meta = [{"vk_id": row["vk_id"], "source_group": row["source_group"],
                       "classification_groups": row["classification_groups"]} for row in candidates]
    if not output.exists():
        return {"checkpoint_version": 1,
                "snapshot": {key: manifest[key] for key in
                             ("snapshot_sha256", "target_id", "target_date", "snapshot_count")},
                "audit_sha256": audit_sha256, "candidate_mode": "unmatched_and_uncertain",
                "absence_confirmed": False, "classification": classification,
                "candidate_manifest": candidate_meta,
                "posts": [{**row, "checkpoint_state": "pending"} for row in candidate_meta],
                "detail_api_attempts_total": 0, "complete": False,
                "warnings": ["candidate classification is not proof of absence",
                             "uncertain candidates require editor review",
                             "shared monthly VK usage and remaining budget are unknown"],
                "budget_mode": "isolated_file_monthly_ledger"}
    try:
        saved = json.loads(output.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise ValueError("invalid details checkpoint") from None
    expected_snapshot = {key: manifest[key] for key in
                         ("snapshot_sha256", "target_id", "target_date", "snapshot_count")}
    if (not isinstance(saved, dict) or saved.get("checkpoint_version") != 1
            or saved.get("snapshot") != expected_snapshot
            or saved.get("audit_sha256") != audit_sha256
            or saved.get("candidate_mode") != "unmatched_and_uncertain"
            or saved.get("absence_confirmed") is not False
            or saved.get("classification") != classification
            or saved.get("candidate_manifest") != candidate_meta
            or saved.get("budget_mode") != "isolated_file_monthly_ledger"
            or not isinstance(saved.get("posts"), list)
            or type(saved.get("detail_api_attempts_total")) is not int
            or saved["detail_api_attempts_total"] < 0):
        raise ValueError("details checkpoint binding mismatch")
    expected = {row["vk_id"]: row for row in candidate_meta}
    seen = set()
    for row in saved["posts"]:
        if not isinstance(row, dict) or row.get("vk_id") not in expected or row["vk_id"] in seen:
            raise ValueError("invalid details checkpoint row")
        source = expected[row["vk_id"]]
        if (row.get("source_group") != source["source_group"]
                or row.get("classification_groups") != source["classification_groups"]
                or row.get("checkpoint_state") not in
                ("pending", "in_progress", "retryable", "done")):
            raise ValueError("details checkpoint candidate mismatch")
        if row["checkpoint_state"] == "done" and not isinstance(row.get("observation_complete"), bool):
            raise ValueError("invalid completed checkpoint row")
        if (row["checkpoint_state"] == "done" and row.get("observation_complete") is True
                and "retrieval_complete" not in row and isinstance(row.get("data"), dict)
                and isinstance(row.get("attachments"), list)):
            row["retrieval_complete"] = True
        seen.add(row["vk_id"])
    if seen != set(expected):
        raise ValueError("details checkpoint candidate coverage mismatch")
    return saved


def _checkpoint_counts(checkpoint, manifest, detail_calls_this_run):
    rows = checkpoint["posts"]
    completed = [row for row in rows if row.get("checkpoint_state") == "done"]
    incomplete = len(rows) - sum(row.get("observation_complete") is True for row in completed)
    source_changed = sum(row.get("source_changed") is True for row in completed)
    unresolved_videos = sum(row.get("unresolved_video_count", 0) for row in completed)
    private_attachments = sum(row.get("private_attachment_count", 0) for row in completed)
    extracted = sum(row.get("observation_complete") is True for row in completed)
    retrieval_complete = sum(row.get("retrieval_complete") is True for row in completed)
    pending = sum(row.get("checkpoint_state") != "done"
                  or row.get("access_key_media_refresh_pending") is True
                  or row.get("unresolved_video_refresh_pending") is True for row in rows)
    review_required = sum(row.get("review_required") is True for row in completed)
    review_reason_counts = {}
    for row in completed:
        codes = row.get("review_reason_codes")
        if not isinstance(codes, list) or not codes:
            if row.get("status") == "review" and row.get("observation_complete") is False:
                codes = ["legacy_review_reason_unavailable"]
            else:
                continue
        for code in codes:
            if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                review_reason_counts[code] = review_reason_counts.get(code, 0) + 1
    checkpoint["complete"] = (pending == 0 and incomplete == 0 and source_changed == 0
                               and unresolved_videos == 0)
    return {
        "selected": len(rows), "processed": len(completed), "unprocessed": pending,
        "extracted": extracted, "observation_complete": extracted,
        "retrieval_complete": retrieval_complete,
        "incomplete": incomplete, "run_complete": checkpoint["complete"],
        "detail_api_attempts_this_run": detail_calls_this_run,
        "detail_api_attempts_prior_runs": checkpoint["detail_api_attempts_total"] - detail_calls_this_run,
        "detail_api_attempts": checkpoint["detail_api_attempts_total"],
        "surface_api_calls": manifest["surface_api_calls"],
        "prior_diagnostic_vk_calls": None, "other_key_vk_calls": None,
        "shared_monthly_remaining": None,
        "unmatched_candidates": manifest["unmatched_candidates"],
        "uncertain_candidates": manifest["uncertain_candidates"],
        "conflicted_excluded": manifest["conflicted_excluded"],
        "source_changed": source_changed, "review_required": review_required,
        "review_reason_counts": review_reason_counts,
        "unresolved_videos": unresolved_videos, "private_attachments": private_attachments,
        "budget_mode": "isolated_file_monthly_ledger",
    }


def run(endpoint, surface_path, audit_path, output, persistent_reserve_call, transport=urlopen,
        max_calls=DEFAULT_MAX_CALLS, max_posts=DEFAULT_MAX_POSTS, refresh_access_key_media=False,
        refresh_unresolved_videos_batch=False):
    if type(max_calls) is not int or max_calls < 1 or type(max_posts) is not int or max_posts < 1:
        raise ValueError("limits must be positive integers")
    if refresh_access_key_media or refresh_unresolved_videos_batch:
        max_calls = min(max_calls, 80)
    if not callable(persistent_reserve_call):
        raise ValueError("persistent budget reserve callback is required")
    output = _private_output_path(output)
    selected, classification, manifest = _read_inputs(surface_path, audit_path)
    if len(selected) > max_posts:
        raise ValueError("candidate post limit exceeded")
    checkpoint = _checkpoint(output, manifest, manifest["audit_sha256"], classification, selected)
    surface_by_id = {candidate["vk_id"]: candidate["surface"] for candidate in selected}
    for row in checkpoint["posts"]:
        if (row.get("checkpoint_state") == "done" and row.get("source_changed") is True
                and row.get("source_changed_fields") == ["attachments"]
                and _saved_attachments_match_surface(surface_by_id.get(row["vk_id"]), row.get("attachments"))):
            row["source_changed"] = False
            row["source_changed_fields"] = []
    _write_private(output, checkpoint)
    if any(row.get("access_key_media_refresh_pending") is True
           or row.get("unresolved_video_refresh_pending") is True for row in checkpoint["posts"]):
        max_calls = min(max_calls, 80)
    prior_detail_calls = checkpoint["detail_api_attempts_total"]
    proxy = ProxyTransport(endpoint, transport)
    reserved_calls = 0

    if refresh_access_key_media:
        for index, row in enumerate(checkpoint["posts"]):
            if (row.get("private_attachment_count", 0) > 0
                    and row.get("access_key_media_refresh_done") is not True):
                checkpoint["posts"][index] = {
                    **row, "checkpoint_state": "retryable",
                    "access_key_media_refresh_pending": True,
                }
        checkpoint["counts"] = _checkpoint_counts(checkpoint, manifest, 0)
        _write_private(output, checkpoint)
    if refresh_unresolved_videos_batch:
        for index, row in enumerate(checkpoint["posts"]):
            if (row.get("checkpoint_state") == "done" and row.get("unresolved_video_count", 0) > 0
                    and row.get("unresolved_video_refresh_done") is not True):
                checkpoint["posts"][index] = {**row, "unresolved_video_refresh_pending": True}
        checkpoint["counts"] = _checkpoint_counts(checkpoint, manifest, 0)
        _write_private(output, checkpoint)

    def reserve_with_ledger(_method):
        nonlocal reserved_calls
        if reserved_calls >= max_calls:
            raise RuntimeError("detail API call limit reached")
        persistent_reserve_call(_method)
        reserved_calls += 1
        checkpoint["detail_api_attempts_total"] += 1
        checkpoint["counts"] = _checkpoint_counts(checkpoint, manifest,
                                                   checkpoint["detail_api_attempts_total"] - prior_detail_calls)
        _write_private(output, checkpoint)

    adapter = VKAdapter(owner=OWNER, service_key=PLACEHOLDER, http_transport=proxy,
                        reserve_call=reserve_with_ledger)
    _write_private(output, checkpoint)
    for index, candidate in enumerate(selected):
        saved = checkpoint["posts"][index]
        refresh_this = (saved.get("access_key_media_refresh_pending") is True
                        or (refresh_access_key_media and saved["checkpoint_state"] == "done"
                            and saved.get("private_attachment_count", 0) > 0
                            and saved.get("access_key_media_refresh_done") is not True))
        if saved["checkpoint_state"] == "done" and not refresh_this:
            continue
        value = candidate["vk_id"]
        checkpoint["posts"][index] = {**saved, "checkpoint_state": "in_progress",
                                       "access_key_media_refresh_pending": refresh_this}
        _write_private(output, checkpoint)
        key = "vk:" + value
        result = adapter.extract(key)
        raw = adapter.raw_posts.get(key)
        complete = bool(result.observation_complete and isinstance(result.data, dict) and isinstance(raw, dict))
        data = result.data if isinstance(result.data, dict) else None
        if refresh_this and (not isinstance(raw, dict) or not isinstance(data, dict)):
            # Keep the last known details intact while retaining durable refresh intent.
            checkpoint["posts"][index] = {
                **saved, "checkpoint_state": "retryable",
                "access_key_media_refresh_pending": True,
            }
            checkpoint["counts"] = _checkpoint_counts(checkpoint, manifest,
                                                       checkpoint["detail_api_attempts_total"] - prior_detail_calls)
            _write_private(output, checkpoint)
            if result.status == "budget_exhausted" or reserved_calls >= max_calls:
                break
            continue
        access_key_embeds = _access_key_video_embeds(adapter, raw) if refresh_this and isinstance(raw, dict) else {}
        if isinstance(data, dict):
            data = dict(data)
            data["videos"] = [
                ({**video, **access_key_embeds[(video.get("owner_id"), video.get("media_id"))],
                  "embed_verified": True, "editor_review_required": True}
                 if isinstance(video, dict)
                 and (video.get("owner_id"), video.get("media_id")) in access_key_embeds else video)
                for video in data.get("videos", [])
            ]
        attachments, private_here = _attachment_details(raw) if isinstance(raw, dict) else ([], 0)
        changed_fields = _source_changed_fields(candidate["surface"], raw) if isinstance(raw, dict) else None
        source_changed = bool(changed_fields)
        videos = data.get("videos", []) if isinstance(data, dict) else []
        unresolved_here = isinstance(videos, list) and any(
            isinstance(video, dict) and video.get("embed_verified") is not True for video in videos)
        needs_review = (candidate["source_group"] == "uncertain" or not complete
                        or source_changed or private_here > 0 or unresolved_here or bool(access_key_embeds))
        reason_codes = []
        if result.status == "review" and result.reason == "ambiguous content or unsupported attachment":
            reason_codes.append("ambiguous_content")
        if result.status == "skipped_editorial":
            reason_codes.append("editorial_skip")
        if result.status == "review" and result.reason == "VK video embed requires verification":
            reason_codes.append("access_key_video_editor_review" if access_key_embeds else "video_unverified")
        if result.status in ("retryable_error", "budget_exhausted", "access_restricted", "auth_required"):
            reason_codes.append(result.status)
        if source_changed:
            reason_codes.append("source_changed")
        if unresolved_here:
            reason_codes.append("video_unverified")
        if private_here:
            reason_codes.append("private_attachment")
        state = ("retryable" if not isinstance(raw, dict)
                 or (not complete and result.status in
                     ("retryable_error", "budget_exhausted", "access_restricted", "auth_required"))
                 else "done")
        checkpoint["posts"][index] = {
            "vk_id": value, "source_group": candidate["source_group"],
            "classification_groups": candidate["classification_groups"],
            "editor_warning": ("WP audit classification is uncertain; editorial review required"
                              if candidate["source_group"] == "uncertain" else None),
            "checkpoint_state": state, "status": result.status,
            "observation_complete": complete,
            "retrieval_complete": isinstance(raw, dict) and isinstance(data, dict),
            "review_reason_codes": sorted(set(reason_codes)),
            "source_changed": source_changed,
            "source_changed_fields": changed_fields,
            "review_required": needs_review,
            "unresolved_video_count": sum(1 for video in videos if isinstance(video, dict)
                                           and video.get("embed_verified") is not True)
                                  if isinstance(videos, list) else 0,
            "private_attachment_count": private_here,
            "access_key_media_refresh_pending": refresh_this and not isinstance(raw, dict),
            "access_key_media_refresh_done": (saved.get("access_key_media_refresh_done") is True
                                                 or (refresh_this and isinstance(raw, dict))),
            "data": data,
            "attachments": attachments,
        }
        checkpoint["counts"] = _checkpoint_counts(checkpoint, manifest,
                                                   checkpoint["detail_api_attempts_total"] - prior_detail_calls)
        _write_private(output, checkpoint)

    # Refresh unresolved players from an exact, small, identity-bound batch. This
    # test-only path avoids the production adapter's stricter player URL policy.
    if refresh_unresolved_videos_batch or any(
            row.get("unresolved_video_refresh_pending") is True for row in checkpoint["posts"]):
        if refresh_unresolved_videos_batch:
            for index, row in enumerate(checkpoint["posts"]):
                if (row.get("checkpoint_state") == "done" and row.get("unresolved_video_count", 0) > 0
                        and row.get("unresolved_video_refresh_done") is not True):
                    checkpoint["posts"][index] = {**row, "unresolved_video_refresh_pending": True}
            _write_private(output, checkpoint)
        candidate_indices = {candidate["vk_id"]: index for index, candidate in enumerate(selected)}
        pending_ids = [row["vk_id"] for row in checkpoint["posts"]
                       if row.get("unresolved_video_refresh_pending") is True]
        for batch_start in range(0, len(pending_ids), MAX_UNRESOLVED_VIDEO_BATCH):
            batch_ids = pending_ids[batch_start:batch_start + MAX_UNRESOLVED_VIDEO_BATCH]
            try:
                response = adapter._api_call(
                    "wall.getById", posts=",".join(batch_ids), copy_history_depth=0)
            except Exception:
                # Do not expose exception text, response content, or query values.
                checkpoint["counts"] = _checkpoint_counts(
                    checkpoint, manifest,
                    checkpoint["detail_api_attempts_total"] - prior_detail_calls)
                _write_private(output, checkpoint)
                break
            items = response.get("items") if isinstance(response, dict) else None
            item_by_id = {}
            valid_batch = isinstance(items, list) and len(items) == len(batch_ids)
            if valid_batch:
                for item in items:
                    if (not isinstance(item, dict) or item.get("owner_id") != OWNER
                            or type(item.get("id")) is not int or item["id"] <= 0):
                        valid_batch = False
                        break
                    identity = f"{OWNER}_{item['id']}"
                    if identity not in batch_ids or identity in item_by_id:
                        valid_batch = False
                        break
                    item_by_id[identity] = item
            if not valid_batch or set(item_by_id) != set(batch_ids):
                checkpoint["counts"] = _checkpoint_counts(
                    checkpoint, manifest,
                    checkpoint["detail_api_attempts_total"] - prior_detail_calls)
                _write_private(output, checkpoint)
                break

            stop_after_row = False
            for identity in batch_ids:
                index = candidate_indices[identity]
                saved = checkpoint["posts"][index]
                old_data = saved.get("data")
                videos = old_data.get("videos") if isinstance(old_data, dict) else None
                raw = item_by_id[identity]
                changed_fields = _source_changed_fields(surface_by_id[identity], raw)
                if changed_fields:
                    # Preserve the last saved extraction, but label it as stale and
                    # require review; never attach freshly fetched players to old text.
                    checkpoint["posts"][index] = {
                        **saved, "source_changed": True,
                        "source_changed_fields": changed_fields,
                        "unresolved_video_refresh_pending": False,
                        "unresolved_video_refresh_done": True,
                        "review_required": True,
                        "review_reason_codes": sorted(set((saved.get("review_reason_codes") or [])
                                                           + ["source_changed"])),
                    }
                    checkpoint["counts"] = _checkpoint_counts(
                        checkpoint, manifest,
                        checkpoint["detail_api_attempts_total"] - prior_detail_calls)
                    _write_private(output, checkpoint)
                    continue
                raw_videos = []
                for position, attachment in enumerate(raw.get("attachments", []), 1):
                    if (isinstance(attachment, dict) and attachment.get("type") == "video"
                            and isinstance(attachment.get("video"), dict)):
                        raw_videos.append((attachment["video"], position))
                expected_video_ids = [(video.get("owner_id"), video.get("media_id"), video.get("order"))
                                      for video in videos if isinstance(video, dict)] if isinstance(videos, list) else []
                actual_video_ids = [(video.get("owner_id"), video.get("id"), order)
                                    for video, order in raw_videos]
                if (not isinstance(videos, list) or not videos
                        or expected_video_ids != actual_video_ids):
                    checkpoint["posts"][index] = {
                        **saved, "unresolved_video_refresh_pending": False,
                        "unresolved_video_refresh_done": True,
                        "source_changed": True,
                        "source_changed_fields": sorted(set((saved.get("source_changed_fields") or [])
                                                              + ["attachments"])),
                        "review_required": True,
                        "review_reason_codes": sorted(set((saved.get("review_reason_codes") or [])
                                                           + ["source_changed"])),
                    }
                    checkpoint["counts"] = _checkpoint_counts(
                        checkpoint, manifest,
                        checkpoint["detail_api_attempts_total"] - prior_detail_calls)
                    _write_private(output, checkpoint)
                    continue

                raw_by_id = {(video.get("owner_id"), video.get("id")): video for video, _ in raw_videos}
                new_videos = []
                refreshed_count = 0
                try:
                    for video in videos:
                        if not isinstance(video, dict) or video.get("embed_verified") is True:
                            new_videos.append(video)
                            continue
                        source_video = raw_by_id[(video["owner_id"], video["media_id"])]
                        if source_video.get("is_private") or source_video.get("content_restricted"):
                            new_videos.append(video)
                            continue
                        embed = _read_only_video_embed(
                            adapter, video["owner_id"], video["media_id"],
                            source_video.get("access_key"))
                        if embed:
                            new_videos.append({**video, **embed, "embed_verified": True,
                                               "editor_review_required": True})
                            refreshed_count += 1
                        else:
                            new_videos.append(video)
                except Exception:
                    checkpoint["posts"][index] = {**saved, "unresolved_video_refresh_pending": True}
                    checkpoint["counts"] = _checkpoint_counts(
                        checkpoint, manifest,
                        checkpoint["detail_api_attempts_total"] - prior_detail_calls)
                    _write_private(output, checkpoint)
                    stop_after_row = True
                    break

                updated_data = {**old_data, "videos": new_videos}
                remaining = sum(1 for video in new_videos if isinstance(video, dict)
                                and video.get("embed_verified") is not True)
                codes = [code for code in saved.get("review_reason_codes", [])
                         if code != "video_unverified"]
                if remaining:
                    codes.append("video_unverified")
                if refreshed_count:
                    codes.append("video_read_only_editor_review")
                checkpoint["posts"][index] = {
                    **saved, "data": updated_data,
                    "unresolved_video_count": remaining,
                    "unresolved_video_refresh_pending": False,
                    "unresolved_video_refresh_done": True,
                    "review_required": True,
                    "review_reason_codes": sorted(set(codes)),
                }
                checkpoint["counts"] = _checkpoint_counts(
                    checkpoint, manifest,
                    checkpoint["detail_api_attempts_total"] - prior_detail_calls)
                _write_private(output, checkpoint)
            if stop_after_row:
                break

    checkpoint["counts"] = _checkpoint_counts(checkpoint, manifest,
                                               checkpoint["detail_api_attempts_total"] - prior_detail_calls)
    _write_private(output, checkpoint)
    return checkpoint["counts"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True, help="loopback credential proxy origin")
    parser.add_argument("--surface", required=True, type=Path, help="protected VK surface snapshot")
    parser.add_argument("--audit", required=True, type=Path, help="protected WordPress audit JSON")
    parser.add_argument("--output", required=True, type=Path, help="protected output outside Git")
    parser.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS)
    parser.add_argument("--max-posts", type=int, default=DEFAULT_MAX_POSTS)
    parser.add_argument("--refresh-access-key-media", action="store_true",
                        help="re-read only completed candidates previously flagged for access-key media; read-only editor review")
    parser.add_argument("--refresh-unresolved-videos-batch", action="store_true",
                        help="refresh unresolved video players via identity-checked wall batches of at most 10")
    parser.add_argument("--experimental-isolated-budget", action="store_true",
                        help="explicitly use a standalone monthly ledger; not shared with service or manual VK calls")
    parser.add_argument("--budget-ledger", required=True, type=Path,
                        help="protected persistent ledger outside Git for this isolated experiment")
    parser.add_argument("--budget-limit", type=int, default=DEFAULT_MONTHLY_LEDGER_LIMIT)
    args = parser.parse_args(argv)
    if not args.experimental_isolated_budget:
        parser.error("--experimental-isolated-budget is required; this ledger is not the shared service budget")
    ledger = FileBudgetLedger(args.budget_ledger, limit=args.budget_limit)
    counts = run(args.endpoint, args.surface, args.audit, args.output,
                 ledger.reserve, max_calls=args.max_calls, max_posts=args.max_posts,
                 refresh_access_key_media=args.refresh_access_key_media,
                 refresh_unresolved_videos_batch=args.refresh_unresolved_videos_batch)
    print(json.dumps(counts, sort_keys=True))
    return 0 if counts["run_complete"] else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        print("detail extraction failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
