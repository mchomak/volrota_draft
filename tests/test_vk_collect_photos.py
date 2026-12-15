import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

import pytest

from scripts import vk_collect_photos as collector


def checkpoint(path, rows):
    path.write_text(json.dumps({
        "checkpoint_version": 1,
        "candidate_mode": "unmatched_and_uncertain",
        "posts": rows,
    }), encoding="utf-8")
    return path


def post(post_id, group, attachments):
    return {"vk_id": f"-158520732_{post_id}", "source_group": group,
            "classification_groups": [group], "checkpoint_state": "done",
            "observation_complete": True, "retrieval_complete": True,
            "attachments": attachments}


def png():
    stream = BytesIO()
    Image.new("RGB", (1, 1)).save(stream, format="PNG")
    return stream.getvalue()


def photo(owner, media, url):
    return {"order": 1, "type": "photo", "metadata": {
        "owner_id": owner, "id": media,
        "sizes": [{"type": "z", "url": url, "width": 100, "height": 100}],
    }}


class FakeAdapter:
    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.calls = []
        self.photo_urls = {}

    def photo(self, post_id, owner, media):
        self.calls.append((post_id, owner, media))
        self.tried_urls = self.photo_urls[(post_id, owner, media)]
        value = self.outcomes[(owner, media)]
        if isinstance(value, Exception):
            raise value
        return value


def test_collects_in_order_deduplicates_and_keeps_group_labels(tmp_path, monkeypatch):
    cp = checkpoint(tmp_path / "details.json", [
        post(11, "uncertain", [photo(-158520732, 91, "https://cdn.invalid/a"),
                                photo(-158520732, 92, "https://cdn.invalid/b")]),
        post(12, "unmatched", [photo(-158520732, 91, "https://cdn.invalid/a")]),
    ])
    body = png()
    details = collector.media.inspect_image(body, "image/png", len(body))
    adapter = FakeAdapter({(-158520732, 91): (body, details),
                           (-158520732, 92): (body, details)})
    monkeypatch.setattr(collector, "_build_adapter", lambda: adapter)
    report = collector.run(cp, tmp_path / "outside", tmp_path / "report.json")
    assert adapter.calls == [("vk:-158520732_11", -158520732, 91),
                             ("vk:-158520732_11", -158520732, 92)]
    assert [row["classification_groups"] for row in report["posts"]] == [["uncertain"], ["unmatched"]]
    assert [entry["order"] for entry in report["photos"]] == [1, 2, 1]
    assert len({entry["sha256"] for entry in report["photos"]}) == 1
    assert "cdn.invalid" not in (tmp_path / "report.json").read_text()


def test_photo_sizes_are_validated_and_ordered_largest_first(tmp_path, monkeypatch):
    attachment = photo(-158520732, 91, "https://cdn.invalid/small")
    attachment["metadata"]["sizes"] = [
        {"url": "https://cdn.invalid/small", "width": 100, "height": 100},
        {"url": "https://cdn.invalid/large", "width": 1600, "height": 1200},
        {"url": "https://cdn.invalid/bad-bool", "width": True, "height": 5000},
        {"url": "https://cdn.invalid/bad-dimensions", "width": "4000", "height": 4000},
    ]
    cp = checkpoint(tmp_path / "details.json", [post(11, "unmatched", [attachment])])
    body = png()
    details = collector.media.inspect_image(body, "image/png", len(body))
    adapter = FakeAdapter({(-158520732, 91): (body, details)})
    monkeypatch.setattr(collector, "_build_adapter", lambda: adapter)

    collector.run(cp, tmp_path / "media", tmp_path / "report.json")

    assert adapter.tried_urls == ["https://cdn.invalid/large", "https://cdn.invalid/small"]


def test_failures_are_safe_editor_review_codes_and_resume_verified_file(tmp_path, monkeypatch):
    from volrota_sync.media import ImageDetails, MediaError

    cp = checkpoint(tmp_path / "details.json", [post(11, "uncertain", [
        photo(-158520732, 91, "https://secret.invalid/x"), photo(-158520732, 92, "https://secret.invalid/y")])])
    media = tmp_path / "outside"
    media.mkdir(mode=0o700)
    first = media / "11" / str(collector._storage_id(-158520732, 91))
    first.parent.mkdir(mode=0o700)
    first.write_bytes(b"a")
    adapter = FakeAdapter({(-158520732, 92): MediaError("https://must-not-leak")})
    monkeypatch.setattr(collector, "_build_adapter", lambda: adapter)
    report = collector.run(cp, media, tmp_path / "report.json")
    assert adapter.calls == [("vk:-158520732_11", -158520732, 92)]
    assert report["photos"][0]["status"] == "review"
    assert report["photos"][0]["reason_code"] == "existing_unverified"
    assert report["photos"][1]["reason_code"] == "download_failed"
    encoded = (tmp_path / "report.json").read_text()
    assert "secret.invalid" not in encoded and "must-not-leak" not in encoded
    assert "review_required" in report["posts"][0]


def test_missing_or_unbounded_urls_are_marked_without_downloader(tmp_path, monkeypatch):
    cp = checkpoint(tmp_path / "details.json", [post(1, "unmatched", [
        {"order": 1, "type": "photo", "metadata": {"owner_id": -158520732, "id": 8, "sizes": []}},
        {"order": 2, "type": "video", "metadata": {"id": 4}},
    ])])
    adapter = FakeAdapter({})
    monkeypatch.setattr(collector, "_build_adapter", lambda: adapter)
    report = collector.run(cp, tmp_path / "media", tmp_path / "report.json")
    assert adapter.calls == []
    assert [item["reason_code"] for item in report["photos"]] == ["url_unavailable"]
    assert report["attachment_reviews"] == []
    assert report["posts"][0]["review_required"] is True


def test_legacy_video_review_record_is_dropped_on_resume(tmp_path, monkeypatch):
    cp = checkpoint(tmp_path / "details.json", [post(11, "unmatched", [
        {"order": 1, "type": "video", "metadata": {"owner_id": -158520732, "id": 99}},
        {"order": 2, "type": "unknown", "metadata": {}},
    ])])
    digest = collector.hashlib.sha256(cp.read_bytes()).hexdigest()
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps({
        "report_version": 1, "checkpoint_sha256": digest,
        "photos": [{"vk_id": "-158520732_11", "order": 1,
                    "status": "review", "reason_code": "unsupported_attachment"}],
        "posts": [],
    }), encoding="utf-8")
    adapter = FakeAdapter({})

    report = collector.run(cp, tmp_path / "media", report_path, adapter=adapter)

    assert adapter.calls == []
    assert report["photos"] == []
    assert [item["order"] for item in report["attachment_reviews"]] == [2]
    assert report["attachment_reviews"][0]["reason_code"] == "unsupported_attachment"


def test_checksum_report_resumes_without_overwriting_media(tmp_path, monkeypatch):
    cp = checkpoint(tmp_path / "details.json", [post(11, "unmatched", [
        photo(-158520732, 91, "https://cdn.invalid/a")])])
    body = png()
    details = collector.media.inspect_image(body, "image/png", len(body))
    first_adapter = FakeAdapter({(-158520732, 91): (body, details)})
    monkeypatch.setattr(collector, "_build_adapter", lambda: first_adapter)
    media, report_path = tmp_path / "media", tmp_path / "report.json"
    report = collector.run(cp, media, report_path)
    target = media / "11" / str(collector._storage_id(-158520732, 91))
    before = target.read_bytes()

    second_adapter = FakeAdapter({})
    resumed = collector.run(cp, media, report_path, adapter=second_adapter)

    assert second_adapter.calls == []
    assert target.read_bytes() == before
    assert resumed["photos"][0]["sha256"] == details.sha256
    assert "https://" not in report_path.read_text()


def test_accepts_signed_photo_owners_and_separates_same_media_id(tmp_path, monkeypatch):
    cp = checkpoint(tmp_path / "details.json", [post(11, "unmatched", [
        photo(271, 91, "https://cdn.invalid/person"),
        photo(-271, 91, "https://cdn.invalid/group"),
    ])])
    body = png()
    details = collector.media.inspect_image(body, "image/png", len(body))
    adapter = FakeAdapter({(271, 91): (body, details), (-271, 91): (body, details)})
    monkeypatch.setattr(collector, "_build_adapter", lambda: adapter)

    report = collector.run(cp, tmp_path / "media", tmp_path / "report.json")

    assert adapter.calls == [("vk:-158520732_11", 271, 91), ("vk:-158520732_11", -271, 91)]
    assert report["photos"][0]["path"] != report["photos"][1]["path"]
    assert all(item["status"] == "downloaded" for item in report["photos"])


@pytest.mark.parametrize("target_kind", ["media", "report"])
def test_rejects_reparse_output_path(tmp_path, target_kind, monkeypatch):
    cp = checkpoint(tmp_path / "details.json", [post(11, "unmatched", [])])
    reparse = tmp_path / "fake-junction"
    original_lstat = Path.lstat

    def lstat(path):
        if path == reparse:
            mode = original_lstat(tmp_path).st_mode
            return SimpleNamespace(st_mode=mode, st_file_attributes=0x400)
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    media = reparse if target_kind == "media" else tmp_path / "media"
    report = reparse / "report.json" if target_kind == "report" else tmp_path / "report.json"

    with pytest.raises(ValueError, match="link"):
        collector.run(cp, media, report)
    assert not (tmp_path / "media").exists()
