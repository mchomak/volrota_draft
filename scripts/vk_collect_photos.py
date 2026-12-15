"""Download checkpoint photo attachments for private editor review only.

The checkpoint contains private source URLs. This command never prints those
URLs, source text, or transport exceptions and never accesses WordPress.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from volrota_sync.adapters.vk import VKAdapter
from volrota_sync import media
from volrota_sync.media import MediaError, PhotoAccessError

OWNER = -158520732
IDENTITY = re.compile(r"-158520732_([1-9][0-9]*)\Z")


def _reject_reparse_components(path):
    """Reject symlinks and Windows reparse points before resolving anything."""
    absolute = Path(os.path.abspath(os.fspath(Path(path).expanduser())))
    cursor = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        cursor /= part
        try:
            details = cursor.lstat()
        except FileNotFoundError:
            continue
        if cursor.is_symlink() or getattr(details, "st_file_attributes", 0) & 0x400:
            raise ValueError("private output path cannot traverse a link")
    return absolute


def _outside_repo(path):
    target = _reject_reparse_components(path)
    try:
        target.relative_to(Path(__file__).resolve().parents[1])
    except ValueError:
        return target
    raise ValueError("private output must be outside the repository")


def _storage_id(owner_id, media_id):
    # media.store_image accepts positive integers. A digest-based key keeps
    # equal VK media ids from different owners in separate files.
    return int(hashlib.sha256(f"{owner_id}:{media_id}".encode("ascii")).hexdigest()[:15], 16)


def _private_json(path, value):
    _reject_reparse_components(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temp = Path(temp_name)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _build_adapter():
    return VKAdapter()


def _load_checkpoint(path):
    try:
        checkpoint = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise ValueError("invalid details checkpoint") from None
    if (not isinstance(checkpoint, dict) or checkpoint.get("checkpoint_version") != 1
            or checkpoint.get("candidate_mode") != "unmatched_and_uncertain"
            or not isinstance(checkpoint.get("posts"), list)):
        raise ValueError("unsupported details checkpoint")
    seen = set()
    for row in checkpoint["posts"]:
        if (not isinstance(row, dict) or not isinstance(row.get("vk_id"), str)
                or not IDENTITY.fullmatch(row["vk_id"]) or row["vk_id"] in seen
                or row.get("source_group") not in ("unmatched", "uncertain")
                or not isinstance(row.get("classification_groups"), list)):
            raise ValueError("invalid candidate row")
        seen.add(row["vk_id"])
    return checkpoint


def _safe_existing(path, expected_digest):
    try:
        _reject_reparse_components(path)
        if not path.is_file():
            return False
        return hashlib.sha256(path.read_bytes()).hexdigest() == expected_digest
    except (OSError, ValueError):
        return False


def run(checkpoint_path, media_dir, report_path, adapter=None):
    checkpoint_path = Path(checkpoint_path).expanduser().resolve()
    media_root = _outside_repo(media_dir)
    report_file = _outside_repo(report_path)
    if media_root == report_file or media_root in report_file.parents or report_file in media_root.parents:
        raise ValueError("media and report paths must be separate")
    media_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _reject_reparse_components(media_root)
    _reject_reparse_components(report_file)
    if hasattr(os, "chmod"):
        os.chmod(media_root, 0o700)
    checkpoint = _load_checkpoint(checkpoint_path)
    digest = hashlib.sha256(checkpoint_path.read_bytes()).hexdigest()
    previous = None
    if report_file.exists():
        try:
            previous = json.loads(report_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise ValueError("invalid photo report") from None
        if (not isinstance(previous, dict) or previous.get("checkpoint_sha256") != digest
                or not isinstance(previous.get("photos"), list)):
            raise ValueError("photo report checkpoint binding mismatch")
    photo_keys = {
        (row["vk_id"], order)
        for row in checkpoint["posts"]
        for order, attachment in enumerate(row.get("attachments", []), 1)
        if isinstance(row.get("attachments"), list)
        and isinstance(attachment, dict) and attachment.get("type") == "photo"
    }
    old = {(row.get("vk_id"), row.get("order")): row for row in (previous or {}).get("photos", [])
           if isinstance(row, dict) and (row.get("vk_id"), row.get("order")) in photo_keys}
    client = adapter or _build_adapter()
    photos, attachment_reviews, post_rows, cache, storage_owners = [], [], [], {}, {}
    for row in checkpoint["posts"]:
        post_id = int(IDENTITY.fullmatch(row["vk_id"]).group(1))
        attachments = row.get("attachments") if isinstance(row.get("attachments"), list) else []
        review = row.get("source_group") == "uncertain" or row.get("review_required") is True
        for order, attachment in enumerate(attachments, 1):
            entry = {"vk_id": row["vk_id"], "source_group": row["source_group"],
                     "classification_groups": row["classification_groups"], "order": order}
            if isinstance(attachment, dict) and attachment.get("type") == "video":
                # Videos are handled by the separate video review stage.
                continue
            if not isinstance(attachment, dict) or attachment.get("type") != "photo":
                entry.update(status="review", reason_code="unsupported_attachment")
                review = True
                attachment_reviews.append(entry)
                continue
            metadata = attachment.get("metadata") if isinstance(attachment.get("metadata"), dict) else {}
            owner, media_id = metadata.get("owner_id"), metadata.get("id")
            sizes = metadata.get("sizes")
            available_sizes = []
            if isinstance(sizes, list):
                for size in sizes:
                    if not isinstance(size, dict):
                        continue
                    width, height, url = size.get("width"), size.get("height"), size.get("url")
                    if (type(width) is int and width > 0 and type(height) is int and height > 0
                            and isinstance(url, str)):
                        available_sizes.append((width * height, url))
            urls = [url for _, url in sorted(available_sizes, key=lambda item: item[0], reverse=True)]
            if type(owner) is not int or owner == 0 or type(media_id) is not int or media_id <= 0 or not urls:
                entry.update(status="review", reason_code="url_unavailable")
                review = True
                photos.append(entry)
                continue
            cache_key = (owner, media_id)
            storage_media_id = _storage_id(owner, media_id)
            storage_identity = storage_owners.setdefault((post_id, storage_media_id), (owner, media_id))
            if storage_identity != (owner, media_id):
                entry.update(status="review", reason_code="storage_identity_collision")
                review = True
                photos.append(entry)
                continue
            destination = media_root / str(post_id) / str(storage_media_id)
            old_entry = old.get((row["vk_id"], order))
            if old_entry and old_entry.get("sha256") and old_entry.get("path") == str(destination):
                if _safe_existing(destination, old_entry["sha256"]):
                    entry.update(status="downloaded", path=str(destination), sha256=old_entry["sha256"],
                                 size=old_entry.get("size"), mime=old_entry.get("mime"))
                    photos.append(entry)
                    cache[cache_key] = old_entry
                    continue
                entry.update(status="review", reason_code="resume_checksum_mismatch")
                review = True
                photos.append(entry)
                continue
            try:
                cached = cache.get(cache_key)
                if cached and _safe_existing(Path(cached["path"]), cached["sha256"]):
                    # Duplicate media is referenced by its original stored path.
                    entry.update(status="downloaded", path=cached["path"], sha256=cached["sha256"],
                                 size=cached["size"], mime=cached["mime"])
                else:
                    _reject_reparse_components(destination)
                    if destination.exists():
                        entry.update(status="review", reason_code="existing_unverified")
                        review = True
                        photos.append(entry)
                        continue
                    key = ("vk:" + row["vk_id"], owner, media_id)
                    if not hasattr(client, "photo_urls"):
                        client.photo_urls = {}
                    client.photo_urls[key] = urls
                    body, details = client.photo(*key)
                    relative = media.store_image(media_root, post_id, storage_media_id, body, details)
                    path = media_root / Path(relative)
                    entry.update(status="downloaded", path=str(path), sha256=details.sha256,
                                 size=details.size, mime=details.content_type)
                    cache[cache_key] = entry
            except PhotoAccessError as exc:
                entry.update(status="review", reason_code=exc.status)
                review = True
            except MediaError:
                entry.update(status="review", reason_code="download_failed")
                review = True
            except Exception:
                entry.update(status="review", reason_code="download_failed")
                review = True
            photos.append(entry)
        post_rows.append({"vk_id": row["vk_id"], "source_group": row["source_group"],
                          "classification_groups": row["classification_groups"],
                          "review_required": review})
        # Persist after every candidate so interrupted runs resume from checksums.
        report = {"report_version": 1, "checkpoint_sha256": digest,
                  "photos": photos, "attachment_reviews": attachment_reviews, "posts": post_rows}
        _private_json(report_file, report)
    report = {"report_version": 1, "checkpoint_sha256": digest,
              "photos": photos, "attachment_reviews": attachment_reviews, "posts": post_rows}
    _private_json(report_file, report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--media-dir", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args(argv)
    report = run(args.checkpoint, args.media_dir, args.report)
    print(json.dumps({"posts": len(report["posts"]), "photos": len(report["photos"]),
                      "editor_review": sum(p["review_required"] for p in report["posts"])}, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        print("photo collection failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
