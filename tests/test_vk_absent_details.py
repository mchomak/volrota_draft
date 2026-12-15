import json
import hashlib
import os
from datetime import datetime, timezone
from urllib.parse import parse_qs
from urllib.error import URLError

import pytest

from scripts.vk_absent_details import (FileBudgetLedger, ProxyTransport, _attachment_details,
                                       _private_attachment, _read_inputs, _read_only_video_embed,
                                       _source_changed_fields, main, run)


class Response:
    def __init__(self, value):
        self.payload = json.dumps(value).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self.payload


def _surface(path, *ids, attachments=None):
    rows = [{"id": f"vk:-158520732_{post_id}", "date": 1798761600 + post_id,
             "text": "Header\nBody",
             "attachments": (attachments or {}).get(post_id, [])} for post_id in ids]
    anchor_id = ids[0]
    path.write_text(json.dumps({
        "complete": True, "target_id": f"-158520732_{anchor_id}",
        "target_date": 1798761600 + anchor_id, "post_count": len(rows), "api_calls": 4, "posts": rows,
    }), encoding="utf-8")
    return path


def _audit(path, surface, unmatched=(), uncertain=(), published=(), draft=(), other_status=()):
    snapshot = json.loads(surface.read_text(encoding="utf-8"))
    data = {"complete": True,
            "snapshot_sha256": hashlib.sha256(surface.read_bytes()).hexdigest(),
            "target_id": snapshot["target_id"], "target_date": snapshot["target_date"],
            "snapshot_count": len(snapshot["posts"])}
    for name, ids in (("unmatched", unmatched), ("uncertain", uncertain), ("published", published),
                      ("draft", draft), ("other_status", other_status)):
        data[name] = [{"vk_id": f"-158520732_{post_id}"} for post_id in ids]
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class MemoryBudget:
    def __init__(self):
        self.calls = []

    def reserve(self, method):
        self.calls.append(method)


def _run(endpoint, surface, audit, output, **kwargs):
    budget = MemoryBudget()
    result = run(endpoint, surface, audit, output, persistent_reserve_call=budget.reserve, **kwargs)
    return result, budget


def test_extracts_only_absent_ids_confirmed_in_surface_and_writes_private_details(tmp_path, capsys):
    media = {post_id: [{"type": "photo", "metadata": {"owner_id": -158520732,
              "id": post_id + 100}}] for post_id in (31, 32, 33)}
    surface = _surface(tmp_path / "surface.json", 31, 32, 33, attachments=media)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(31, 32), uncertain=(33,))
    calls = []

    def transport(request, timeout):
        fields = parse_qs(request.data.decode())
        method = request.full_url.rsplit("/", 1)[-1]
        calls.append((method, fields))
        assert "access_token" not in fields
        post_id = int(fields["posts"][0].rsplit("_", 1)[1])
        return Response({"response": {"items": [{
            "owner_id": -158520732,
            "id": post_id,
            "date": 1798761600 + post_id,
            "post_type": "post",
            "text": "Header\nBody",
            "attachments": [{"type": "photo", "photo": {
                "owner_id": -158520732, "id": post_id + 100,
                "sizes": [{"type": "x", "width": 10, "height": 20,
                           "url": f"https://cdn.test/photo/{post_id}?sig=private"}],
            }}],
        }]}})

    output = tmp_path / "private" / "details.json"
    result, budget = _run("http://127.0.0.1:8899", surface, audit, output, transport=transport)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert [row["vk_id"] for row in saved["posts"]] == ["-158520732_31", "-158520732_32", "-158520732_33"]
    assert [row["source_group"] for row in saved["posts"]] == ["unmatched", "unmatched", "uncertain"]
    assert "uncertain" in saved["posts"][2]["editor_warning"]
    assert [method for method, _ in calls] == ["wall.getById"] * 3
    assert budget.calls == ["wall.getById"] * 3
    assert saved["posts"][0]["data"]["text"] == "Body"
    assert saved["posts"][0]["data"]["published_at"] == "2027-01-01T00:00:31+00:00"
    assert saved["posts"][0]["attachments"][0]["metadata"]["sizes"][0]["url"].endswith("?sig=private")
    assert result["selected"] == 3 and result["extracted"] == 3 and result["incomplete"] == 0
    assert result["unmatched_candidates"] == 2 and result["uncertain_candidates"] == 1
    assert saved["absence_confirmed"] is False
    assert result["budget_mode"] == "isolated_file_monthly_ledger"
    assert "Body" not in capsys.readouterr().out
    if os.name == "posix":
        assert output.stat().st_mode & 0o777 == 0o600


def test_unresolved_public_video_is_reported_without_fabricated_iframe(tmp_path):
    surface = _surface(tmp_path / "surface.json", 41,
                       attachments={41: [{"type": "video", "metadata": {"owner_id": -158520732, "id": 91}}]})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(41,))
    calls = []

    def transport(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        fields = parse_qs(request.data.decode())
        calls.append((method, fields))
        if method == "wall.getById":
            return Response({"response": {"items": [{
                "owner_id": -158520732, "id": 41, "date": 1798761641,
                "post_type": "post", "text": "Header\nBody", "attachments": [
                    {"type": "video", "video": {"owner_id": -158520732, "id": 91}},
                ],
            }]}})
        return Response({"response": {"items": []}})

    output = tmp_path / "private" / "details.json"
    result, budget = _run("http://127.0.0.1:8899", surface, audit, output, transport=transport)
    video = json.loads(output.read_text(encoding="utf-8"))["posts"][0]["data"]["videos"][0]
    assert [method for method, _ in calls] == ["wall.getById", "video.get"]
    assert budget.calls == ["wall.getById", "video.get"]
    assert result["unresolved_videos"] == 1
    assert "embed_url" not in video and video["embed_verified"] is False


def test_verified_video_player_is_preserved_as_iframe_url_without_video_lookup(tmp_path):
    surface = _surface(tmp_path / "surface.json", 45,
                       attachments={45: [{"type": "video", "metadata": {"owner_id": -158520732, "id": 95}}]})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(45,))
    calls = []
    player = "https://vk.ru/video_ext.php?oid=-158520732&id=95&autoplay=0"

    def transport(request, timeout):
        calls.append(request.full_url.rsplit("/", 1)[-1])
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 45, "date": 1798761645,
            "post_type": "post", "text": "Header\nBody", "attachments": [
                {"type": "video", "video": {"owner_id": -158520732, "id": 95,
                 "player": player}},
            ],
        }]}})

    output = tmp_path / "private" / "details.json"
    result, budget = _run("http://127.0.0.1:8899", surface, audit, output, transport=transport)
    video = json.loads(output.read_text(encoding="utf-8"))["posts"][0]["data"]["videos"][0]
    assert calls == ["wall.getById"]
    assert video["embed_verified"] is True and video["embed_url"] == player
    assert result["unresolved_videos"] == 0


def test_video_access_key_is_not_private_and_never_exported(tmp_path):
    surface = _surface(tmp_path / "surface.json", 51,
                       attachments={51: [{"type": "video", "metadata": {"owner_id": -158520732, "id": 92}}]})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(51,))
    calls = []

    def transport(request, timeout):
        calls.append(request.full_url.rsplit("/", 1)[-1])
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 51, "date": 1798761651,
            "post_type": "post", "text": "Header\nBody", "attachments": [
                {"type": "video", "video": {"owner_id": -158520732, "id": 92,
                 "access_key": "never-export-this", "player": "https://vk.ru/video_ext.php?secret=x"}},
            ],
        }]}})

    output = tmp_path / "private" / "details.json"
    result, budget = _run("http://127.0.0.1:8899", surface, audit, output, transport=transport)
    saved = output.read_text(encoding="utf-8")
    assert calls == ["wall.getById"]
    assert "never-export-this" not in saved and "secret=x" not in saved
    assert result["private_attachments"] == 0
    assert result["unresolved_videos"] == 1


def test_access_key_does_not_make_photo_private_and_photo_urls_are_retained():
    photo = {"owner_id": -158520732, "id": 601, "access_key": "private-key",
             "sizes": [{"type": "x", "width": 10, "height": 20,
                        "url": "https://cdn.test/photo.jpg?sig=private"}]}
    assert _private_attachment(photo) is False
    rows, private_count = _attachment_details({"attachments": [{"type": "photo", "photo": photo}]})
    assert private_count == 0
    assert rows[0]["metadata"]["sizes"][0]["url"].endswith("?sig=private")
    assert "private-key" not in json.dumps(rows)


def test_attachment_snapshot_ignores_volatile_fields_but_detects_meaningful_changes():
    surface_row = {"date": 1, "text": "body", "is_pinned": False, "has_repost": False,
                   "attachments": [{"type": "photo", "metadata": {
                       "owner_id": -158520732, "id": 601, "track_code": "old",
                       "views": 2, "local_views": 1, "caption": "cover"}}]}
    current = {"date": 1, "text": "body", "is_pinned": False, "copy_history": [],
               "attachments": [{"type": "photo", "photo": {
                   "owner_id": -158520732, "id": 601, "track_code": "new",
                   "views": 20, "local_views": 10, "caption": "cover"}}]}
    assert _source_changed_fields(surface_row, current) == []
    current["attachments"][0]["photo"]["caption"] = "changed"
    assert _source_changed_fields(surface_row, current) == ["attachments"]
    current["attachments"][0]["photo"]["caption"] = "cover"
    current["attachments"][0]["photo"]["id"] = 602
    assert _source_changed_fields(surface_row, current) == ["attachments"]


def test_refresh_access_key_video_candidates_only_and_keeps_review_data_private(tmp_path):
    surface = _surface(tmp_path / "surface.json", 153,
                       attachments={153: [{"type": "video", "metadata": {"owner_id": -158520732, "id": 953}}]})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(153,))
    output = tmp_path / "private" / "details.json"
    first_calls = []

    def original(request, timeout):
        first_calls.append(request.full_url.rsplit("/", 1)[-1])
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 153, "date": 1798761753, "post_type": "post",
            "text": "Header\nBody", "attachments": [{"type": "video", "video": {
                "owner_id": -158520732, "id": 953, "access_key": "access123"}}],
        }]}})

    first, _ = _run("http://127.0.0.1:8899", surface, audit, output, transport=original)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert first_calls == ["wall.getById"]
    # Simulate the prior checkpoint version, which classified access_key as private.
    saved["posts"][0]["private_attachment_count"] = 1
    output.write_text(json.dumps(saved), encoding="utf-8")
    calls = []
    player = "https://vk.ru/video_ext.php?oid=-158520732&id=953&hash=signed"

    def refreshed(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        calls.append((method, parse_qs(request.data.decode())))
        if method == "video.get":
            fields = parse_qs(request.data.decode())
            assert fields["videos"] == ["-158520732_953_access123"]
            return Response({"response": {"items": [{
                "owner_id": -158520732, "id": 953, "player": player,
            }]}})
        return original(request, timeout)

    result, _ = _run("http://127.0.0.1:8899", surface, audit, output, transport=refreshed,
                     refresh_access_key_media=True)
    saved_text = output.read_text(encoding="utf-8")
    saved = json.loads(saved_text)
    row = saved["posts"][0]
    video = row["data"]["videos"][0]
    assert [method for method, _ in calls] == ["wall.getById", "video.get"]
    assert video["embed_url"] == player + "&autoplay=0" and "editor_review_required" in video
    assert video["iframe_html"].startswith('<iframe src="https://vk.ru/video_ext.php?')
    assert "&amp;" in video["iframe_html"]
    assert "access123" not in saved_text
    assert result["retrieval_complete"] == 1 and result["observation_complete"] == 1
    assert row["status"] == "review" and row["review_required"] is True
    assert row["review_reason_codes"] == ["access_key_video_editor_review"]


@pytest.mark.parametrize("failure", ["video_transport", "budget"])
def test_access_key_media_refresh_intent_survives_failure_and_resumes(tmp_path, failure, monkeypatch):
    monkeypatch.setattr("volrota_sync.adapters.vk.time.sleep", lambda _delay: None)
    surface = _surface(tmp_path / "surface.json", 154,
                       attachments={154: [{"type": "video", "metadata": {"owner_id": -158520732, "id": 954}}]})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(154,))
    output = tmp_path / "private" / "details.json"
    player = "https://vk.ru/video_ext.php?oid=-158520732&id=954&hash=again"

    def wall_response():
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 154, "date": 1798761754, "post_type": "post",
            "text": "Header\nBody", "attachments": [{"type": "video", "video": {
                "owner_id": -158520732, "id": 954, "access_key": "resume123"}}],
        }]}})

    _run("http://127.0.0.1:8899", surface, audit, output,
         transport=lambda request, timeout: wall_response())
    saved = json.loads(output.read_text(encoding="utf-8"))
    saved["posts"][0]["private_attachment_count"] = 1
    output.write_text(json.dumps(saved), encoding="utf-8")

    first_methods = []

    def interrupted(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        first_methods.append(method)
        if method == "wall.getById":
            return wall_response()
        if failure == "video_transport":
            raise URLError("simulated interruption")
        return Response({"response": {"items": []}})

    if failure == "budget":
        # VKAdapter wraps reserve failures in VKApiError(budget_exhausted).
        with pytest.raises(Exception):
            _run("http://127.0.0.1:8899", surface, audit, output, transport=interrupted,
                 max_calls=1, refresh_access_key_media=True)
        assert first_methods == ["wall.getById"]
    else:
        with pytest.raises(Exception):
            _run("http://127.0.0.1:8899", surface, audit, output, transport=interrupted,
                 refresh_access_key_media=True)
        assert first_methods == ["wall.getById", "video.get", "video.get", "video.get"]

    checkpoint = json.loads(output.read_text(encoding="utf-8"))
    assert checkpoint["posts"][0]["access_key_media_refresh_pending"] is True

    resumed_methods = []

    def resumed(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        resumed_methods.append(method)
        if method == "video.get":
            assert parse_qs(request.data.decode())["videos"] == ["-158520732_954_resume123"]
            return Response({"response": {"items": [{
                "owner_id": -158520732, "id": 954, "player": player,
            }]}})
        return wall_response()

    result, _ = _run("http://127.0.0.1:8899", surface, audit, output, transport=resumed)
    final = json.loads(output.read_text(encoding="utf-8"))
    row = final["posts"][0]
    assert resumed_methods == ["wall.getById", "video.get"]
    assert row["access_key_media_refresh_pending"] is False
    assert row["access_key_media_refresh_done"] is True
    assert row["data"]["videos"][0]["embed_url"] == player + "&autoplay=0"
    assert result["detail_api_attempts"] == checkpoint["detail_api_attempts_total"] + 2


def test_refresh_budget_stop_preserves_all_checkpoint_data_and_resumes_pending_rows(tmp_path):
    ids = (201, 202, 203)
    attachments = {post_id: [{"type": "video", "metadata": {
        "owner_id": -158520732, "id": post_id + 1000}}] for post_id in ids}
    surface = _surface(tmp_path / "surface.json", *ids, attachments=attachments)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=ids)
    output = tmp_path / "private" / "details.json"

    def transport_for(request, timeout):
        fields = parse_qs(request.data.decode())
        method = request.full_url.rsplit("/", 1)[-1]
        if method == "wall.getById":
            post_id = int(fields["posts"][0].rsplit("_", 1)[1])
            media_id = post_id + 1000
            return Response({"response": {"items": [{
                "owner_id": -158520732, "id": post_id, "date": 1798761600 + post_id,
                "post_type": "post", "text": "Header\nBody", "attachments": [{
                    "type": "video", "video": {"owner_id": -158520732, "id": media_id,
                                                       "access_key": "key" + str(post_id)}}],
            }]}})
        media_id = int(fields["videos"][0].split("_")[1])
        owner_id = -158520732
        return Response({"response": {"items": [{
            "owner_id": owner_id, "id": media_id,
            "player": f"https://vk.ru/video_ext.php?oid={owner_id}&id={media_id}&hash=verified",
        }]}})

    _run("http://127.0.0.1:8899", surface, audit, output, transport=transport_for)
    saved = json.loads(output.read_text(encoding="utf-8"))
    for row in saved["posts"]:
        row["private_attachment_count"] = 1
    output.write_text(json.dumps(saved), encoding="utf-8")
    old_data = {row["vk_id"]: row["data"] for row in saved["posts"]}

    calls = []

    def capped_transport(request, timeout):
        calls.append(request.full_url.rsplit("/", 1)[-1])
        return transport_for(request, timeout)

    limited, _ = _run("http://127.0.0.1:8899", surface, audit, output,
                      transport=capped_transport, max_calls=2, refresh_access_key_media=True)
    after_cap = json.loads(output.read_text(encoding="utf-8"))
    assert calls == ["wall.getById", "video.get"]
    assert limited["unprocessed"] == 2
    assert after_cap["posts"][0]["access_key_media_refresh_done"] is True
    for row in after_cap["posts"][1:]:
        assert row["access_key_media_refresh_pending"] is True
        assert row["checkpoint_state"] == "retryable"
        assert row["data"] == old_data[row["vk_id"]]

    resumed_calls = []

    def resumed_transport(request, timeout):
        resumed_calls.append(request.full_url.rsplit("/", 1)[-1])
        return transport_for(request, timeout)

    _run("http://127.0.0.1:8899", surface, audit, output, transport=resumed_transport)
    final = json.loads(output.read_text(encoding="utf-8"))
    assert resumed_calls == ["wall.getById", "video.get", "wall.getById", "video.get"]
    assert all(row["access_key_media_refresh_pending"] is False
               and row["access_key_media_refresh_done"] is True for row in final["posts"])


@pytest.mark.parametrize("observation_complete,expected", [(True, 1), (False, 0)])
def test_legacy_checkpoint_retrieval_migration_is_evidence_gated(
        tmp_path, observation_complete, expected):
    surface = _surface(tmp_path / "surface.json", 281)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(281,))
    output = tmp_path / "private" / "details.json"

    def response(request, timeout):
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 281, "date": 1798761881,
            "post_type": "post", "text": "Header\nBody", "attachments": [],
        }]}})

    _run("http://127.0.0.1:8899", surface, audit, output, transport=response)
    saved = json.loads(output.read_text(encoding="utf-8"))
    row = saved["posts"][0]
    row.pop("retrieval_complete")
    row["observation_complete"] = observation_complete
    output.write_text(json.dumps(saved), encoding="utf-8")

    calls = []
    result, _ = _run("http://127.0.0.1:8899", surface, audit, output,
                     transport=lambda request, timeout: calls.append(request))
    migrated = json.loads(output.read_text(encoding="utf-8"))["posts"][0]
    assert calls == []
    assert result["retrieval_complete"] == expected
    assert migrated.get("retrieval_complete") is (True if expected else None)


@pytest.mark.parametrize("actual_id,should_clear", [(701, True), (702, False)])
def test_legacy_attachment_diff_migration_requires_stable_metadata_match(
        tmp_path, actual_id, should_clear):
    media_meta = {"owner_id": -158520732, "id": 701, "track_code": "surface",
                  "views": 10, "local_views": 4}
    surface = _surface(tmp_path / "surface.json", 291,
                       attachments={291: [{"type": "photo", "metadata": media_meta}]})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(291,))
    output = tmp_path / "private" / "details.json"

    def response(request, timeout):
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 291, "date": 1798761891,
            "post_type": "post", "text": "Header\nBody", "attachments": [{
                "type": "photo", "photo": {
                    "owner_id": -158520732, "id": actual_id,
                    "track_code": "dynamic", "views": 35, "local_views": 16,
                    "sizes": [{"type": "x", "url": "https://cdn.test/photo?signature=private"}],
                },
            }],
        }]}})

    _run("http://127.0.0.1:8899", surface, audit, output, transport=response)
    saved = json.loads(output.read_text(encoding="utf-8"))
    row = saved["posts"][0]
    row["source_changed"] = True
    row["source_changed_fields"] = ["attachments"]
    old_status = row["status"]
    old_review = row["review_required"]
    output.write_text(json.dumps(saved), encoding="utf-8")

    calls = []
    result, _ = _run("http://127.0.0.1:8899", surface, audit, output,
                     transport=lambda request, timeout: calls.append(request))
    migrated = json.loads(output.read_text(encoding="utf-8"))["posts"][0]
    assert calls == []
    assert migrated["source_changed"] is (not should_clear)
    assert migrated["source_changed_fields"] == ([] if should_clear else ["attachments"])
    assert migrated["status"] == old_status and migrated["review_required"] is old_review
    assert result["source_changed"] == (0 if should_clear else 1)


def test_read_only_video_embed_drops_known_ref_and_rejects_unknown_query_names():
    class VideoAdapter:
        def __init__(self, player):
            self.player = player
            self.calls = []

        def _api_call(self, method, **params):
            self.calls.append((method, params))
            return {"items": [{"owner_id": -158520732, "id": 22541, "player": self.player}]}

    adapter = VideoAdapter("https://vkvideo.ru/video_ext.php?oid=-158520732&id=22541&hash=privateSig&__ref=tracking")
    embed = _read_only_video_embed(adapter, -158520732, 22541, None)
    assert adapter.calls == [("video.get", {"videos": "-158520732_22541"})]
    assert embed["embed_url"] == (
        "https://vkvideo.ru/video_ext.php?oid=-158520732&id=22541&hash=privateSig&autoplay=0")
    assert "__ref" not in embed["iframe_html"] and "tracking" not in embed["iframe_html"]
    assert "privateSig" not in json.dumps(adapter.calls)

    adapter = VideoAdapter("https://vkvideo.ru/video_ext.php?oid=-158520732&id=22541&hash=privateSig&unknown=x")
    assert _read_only_video_embed(adapter, -158520732, 22541, None) is None


def test_unresolved_video_batch_uses_exact_ids_and_persists_sanitized_players(tmp_path):
    ids = (301, 302)
    media_ids = {301: 1301, 302: 1302}
    surface = _surface(tmp_path / "surface.json", *ids, attachments={
        post_id: [{"type": "video", "metadata": {"owner_id": -158520732,
                                                       "id": media_ids[post_id]}}
                  for _ in range(1)] for post_id in ids})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=ids)
    output = tmp_path / "private" / "details.json"

    def initial(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        fields = parse_qs(request.data.decode())
        if method == "video.get":
            return Response({"response": {"items": []}})
        post_id = int(fields["posts"][0].rsplit("_", 1)[1])
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": post_id, "date": 1798761600 + post_id,
            "post_type": "post", "text": "Header\nBody", "attachments": [{
                "type": "video", "video": {"owner_id": -158520732,
                                                "id": media_ids[post_id], "access_key": "key" + str(post_id)}}],
        }]}})

    _run("http://127.0.0.1:8899", surface, audit, output, transport=initial)
    saved = json.loads(output.read_text(encoding="utf-8"))
    for row in saved["posts"]:
        row["unresolved_video_count"] = 1
    output.write_text(json.dumps(saved), encoding="utf-8")
    old_status = {row["vk_id"]: row["status"] for row in saved["posts"]}
    calls = []

    def refresh(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        fields = parse_qs(request.data.decode())
        calls.append((method, fields))
        if method == "wall.getById":
            assert fields["posts"] == ["-158520732_301,-158520732_302"]
            rows = []
            for post_id in reversed(ids):
                rows.append({
                    "owner_id": -158520732, "id": post_id,
                    "date": 1798761600 + post_id, "post_type": "post", "text": "Header\nBody",
                    "attachments": [{"type": "video", "video": {
                        "owner_id": -158520732, "id": media_ids[post_id],
                        "access_key": "key" + str(post_id)}}],
                })
            return Response({"response": {"items": rows}})
        video_id = int(fields["videos"][0].split("_")[1])
        post_id = video_id - 1000
        assert fields["videos"] == [f"-158520732_{video_id}_key{post_id}"]
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": video_id,
            "player": f"https://vkvideo.ru/video_ext.php?oid=-158520732&id={video_id}&hash=sig{post_id}&__ref=tracking",
        }]}})

    result, _ = _run("http://127.0.0.1:8899", surface, audit, output,
                     transport=refresh, refresh_unresolved_videos_batch=True)
    final = json.loads(output.read_text(encoding="utf-8"))
    assert [method for method, _ in calls] == ["wall.getById", "video.get", "video.get"]
    assert result["detail_api_attempts_this_run"] == 3
    for row in final["posts"]:
        video = row["data"]["videos"][0]
        assert video["embed_verified"] is True and video["editor_review_required"] is True
        assert "__ref" not in video["embed_url"] and "tracking" not in video["iframe_html"]
        assert row["status"] == old_status[row["vk_id"]]
        assert row["unresolved_video_refresh_pending"] is False
        assert row["unresolved_video_refresh_done"] is True


def test_unresolved_video_batch_fails_closed_when_source_text_or_attachment_changed(tmp_path):
    media_id = 1404
    surface = _surface(tmp_path / "surface.json", 304, attachments={
        304: [{"type": "video", "metadata": {
            "owner_id": -158520732, "id": media_id, "label": "original"}}]})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(304,))
    output = tmp_path / "private" / "details.json"

    def initial(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        fields = parse_qs(request.data.decode())
        if method == "video.get":
            return Response({"response": {"items": []}})
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 304, "date": 1798761904,
            "post_type": "post", "text": "Header\nBody", "attachments": [{
                "type": "video", "video": {"owner_id": -158520732, "id": media_id,
                                                "label": "original"}}],
        }]}})

    _run("http://127.0.0.1:8899", surface, audit, output, transport=initial)
    checkpoint = json.loads(output.read_text(encoding="utf-8"))
    row = checkpoint["posts"][0]
    row["unresolved_video_count"] = 1
    old_data = row["data"]
    old_status = row["status"]
    output.write_text(json.dumps(checkpoint), encoding="utf-8")
    calls = []

    def changed_source(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        calls.append(method)
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 304, "date": 1798761904,
            "post_type": "post", "text": "Changed headline\nChanged body", "attachments": [{
                "type": "video", "video": {"owner_id": -158520732, "id": media_id,
                                                "label": "changed"}}],
        }]}})

    _run("http://127.0.0.1:8899", surface, audit, output, transport=changed_source,
         refresh_unresolved_videos_batch=True)
    final = json.loads(output.read_text(encoding="utf-8"))["posts"][0]
    assert calls == ["wall.getById"]
    assert final["source_changed"] is True
    assert final["source_changed_fields"] == ["text", "attachments"]
    assert final["data"] == old_data
    assert final["status"] == old_status and final["review_required"] is True
    assert final["unresolved_video_count"] == 1
    assert final["unresolved_video_refresh_pending"] is False


def test_proxy_rejects_non_loopback_and_methods_outside_allowlist():
    with pytest.raises(ValueError):
        ProxyTransport("https://example.test")
    proxy = ProxyTransport("http://127.0.0.1:8899", lambda *_args, **_kwargs: Response({}))
    from urllib.request import Request
    with pytest.raises(ValueError):
        proxy(Request("https://api.vk.com/method/wall.get", data=b"owner_id=-158520732"))
    with pytest.raises(ValueError):
        proxy(Request("https://api.vk.com/method/video.get", data=b"videos=-158520732_1_credential"))


def test_rejects_audit_identity_outside_surface_and_output_inside_repo(tmp_path):
    surface = _surface(tmp_path / "surface.json", 61)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(61, 62))
    calls = []
    output = tmp_path / "private" / "details.json"
    with pytest.raises(ValueError, match="outside surface"):
        _run("http://127.0.0.1:8899", surface, audit, output,
             transport=lambda request, timeout: calls.append(request) or Response({"response": {"items": []}}))
    assert calls == []
    valid_audit = _audit(tmp_path / "valid-audit.json", surface, unmatched=(61,))
    with pytest.raises(ValueError, match="outside the repository"):
        _run("http://127.0.0.1:8899", surface, valid_audit,
             os.path.join(os.path.dirname(__file__), "private.json"),
             transport=lambda request, timeout: calls.append(request) or Response({"response": {"items": []}}))
    assert calls == []


def test_exclusion_status_wins_classification_conflicts_and_uncertain_is_kept(tmp_path):
    surface = _surface(tmp_path / "surface.json", 111, 112, 113, 114)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(111, 112), uncertain=(112, 113),
                   published=(111,), draft=(114,), other_status=(114,))
    calls = []

    def transport(request, timeout):
        calls.append(parse_qs(request.data.decode())["posts"][0])
        post_id = int(calls[-1].rsplit("_", 1)[1])
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": post_id, "date": 1798761600 + post_id,
            "post_type": "post", "text": "Header\nBody", "attachments": [],
        }]}})

    output = tmp_path / "private" / "details.json"
    result, _budget = _run("http://127.0.0.1:8899", surface, audit, output, transport=transport)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert calls == ["-158520732_112", "-158520732_113"]
    assert [row["source_group"] for row in saved["posts"]] == ["uncertain", "uncertain"]
    assert result["conflicted_excluded"] == 1
    assert result["uncertain_candidates"] == 2
    assert saved["absence_confirmed"] is False
    assert saved["classification"][0] == {"vk_id": "-158520732_111", "groups": ["unmatched", "published"],
                                         "decision": "excluded_conflict"}


@pytest.mark.parametrize("field,value", [
    ("snapshot_sha256", "0" * 64), ("target_id", "-158520732_999"),
    ("target_date", 123), ("snapshot_count", 99),
])
def test_audit_manifest_mismatch_blocks_vk_calls(tmp_path, field, value):
    surface = _surface(tmp_path / "surface.json", 121)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(121,))
    report = json.loads(audit.read_text(encoding="utf-8"))
    report[field] = value
    audit.write_text(json.dumps(report), encoding="utf-8")
    calls = []
    with pytest.raises(ValueError):
        _run("http://127.0.0.1:8899", surface, audit, tmp_path / "private" / "details.json",
             transport=lambda *args, **kwargs: calls.append(args) or Response({"response": {"items": []}}))
    assert calls == []


def test_snapshot_owner_duplicate_ids_and_incomplete_partition_fail_closed(tmp_path):
    surface = _surface(tmp_path / "surface.json", 131, 132)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(131,))
    report = json.loads(audit.read_text(encoding="utf-8"))
    report["unmatched"].append({"vk_id": "-158520732_131"})
    audit.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate identity"):
        _read_inputs(surface, audit)
    report["unmatched"] = [{"vk_id": "-158520732_131"}]
    report["uncertain"] = [{"vk_id": "-158520732_132"}]
    audit.write_text(json.dumps(report), encoding="utf-8")
    candidates, _classification, _counts = _read_inputs(surface, audit)
    assert [candidate["source_group"] for candidate in candidates] == ["unmatched", "uncertain"]

    report["unmatched"] = [{"vk_id": "-999_131"}]
    audit.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ValueError, match="owner"):
        _read_inputs(surface, audit)


def test_snapshot_duplicate_ids_and_missing_call_count_fail_closed(tmp_path):
    surface = _surface(tmp_path / "surface.json", 135)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(135,))
    snapshot = json.loads(surface.read_text(encoding="utf-8"))
    snapshot["posts"].append(dict(snapshot["posts"][0]))
    snapshot["post_count"] = 2
    surface.write_text(json.dumps(snapshot), encoding="utf-8")
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(135,))
    with pytest.raises(ValueError, match="duplicate surface"):
        _read_inputs(surface, audit)

    surface = _surface(tmp_path / "surface.json", 136)
    snapshot = json.loads(surface.read_text(encoding="utf-8"))
    del snapshot["api_calls"]
    surface.write_text(json.dumps(snapshot), encoding="utf-8")
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(136,))
    with pytest.raises(ValueError, match="API call count"):
        _read_inputs(surface, audit)

def test_source_change_is_saved_for_editor_review(tmp_path):
    surface = _surface(tmp_path / "surface.json", 141)
    report = json.loads(surface.read_text(encoding="utf-8"))
    report["posts"][0]["text"] = "Old\nBody"
    surface.write_text(json.dumps(report), encoding="utf-8")
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(141,))

    def transport(request, timeout):
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 141, "date": 1798761741,
            "post_type": "post", "text": "Header\nBody", "attachments": [],
        }]}})

    output = tmp_path / "private" / "details.json"
    result, _budget = _run("http://127.0.0.1:8899", surface, audit, output, transport=transport)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["posts"][0]["source_changed"] is True
    assert saved["posts"][0]["review_required"] is True
    assert result["source_changed"] == 1 and result["review_required"] == 1


def test_source_attachment_order_change_is_marked_for_review(tmp_path):
    attachment_rows = [{"type": "photo", "metadata": {"owner_id": -158520732, "id": media_id}}
                       for media_id in (201, 202)]
    surface = _surface(tmp_path / "surface.json", 171, attachments={171: attachment_rows})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(171,))

    def transport(request, timeout):
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 171, "date": 1798761771,
            "post_type": "post", "text": "Header\nBody", "attachments": [
                {"type": "photo", "photo": {"owner_id": -158520732, "id": 202,
                 "sizes": [{"url": "https://cdn.test/202", "width": 1, "height": 1}]}},
                {"type": "photo", "photo": {"owner_id": -158520732, "id": 201,
                 "sizes": [{"url": "https://cdn.test/201", "width": 1, "height": 1}]}},
            ],
        }]}})

    output = tmp_path / "private" / "details.json"
    result, _budget = _run("http://127.0.0.1:8899", surface, audit, output, transport=transport)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["posts"][0]["source_changed_fields"] == ["attachments"]
    assert result["source_changed"] == 1 and result["run_complete"] is False


def test_resume_skips_checkpointed_posts_and_retries_only_uncollected_posts(tmp_path, monkeypatch):
    surface = _surface(tmp_path / "surface.json", 151, 152)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(151, 152))
    output = tmp_path / "private" / "details.json"
    requested_first_run = []

    def first_transport(request, timeout):
        post_id = int(parse_qs(request.data.decode())["posts"][0].rsplit("_", 1)[1])
        requested_first_run.append(post_id)
        if post_id == 152:
            raise URLError("simulated connection failure")
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": post_id, "date": 1798761600 + post_id,
            "post_type": "post", "text": "Header\nBody", "attachments": [],
        }]}})

    monkeypatch.setattr("volrota_sync.adapters.vk.time.sleep", lambda _delay: None)
    first_budget = MemoryBudget()
    first = run("http://127.0.0.1:8899", surface, audit, output, first_budget.reserve,
                transport=first_transport)
    checkpoint = json.loads(output.read_text(encoding="utf-8"))
    assert first["run_complete"] is False and first["unprocessed"] == 1
    assert checkpoint["posts"][0]["checkpoint_state"] == "done"
    assert checkpoint["posts"][1]["checkpoint_state"] == "retryable"

    requested_second_run = []

    def second_transport(request, timeout):
        post_id = int(parse_qs(request.data.decode())["posts"][0].rsplit("_", 1)[1])
        requested_second_run.append(post_id)
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": post_id, "date": 1798761600 + post_id,
            "post_type": "post", "text": "Header\nBody", "attachments": [],
        }]}})

    second_budget = MemoryBudget()
    second = run("http://127.0.0.1:8899", surface, audit, output, second_budget.reserve,
                 transport=second_transport)
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert requested_first_run.count(151) == 1
    assert requested_second_run == [152]
    assert second["run_complete"] is True and second["unprocessed"] == 0
    assert second["detail_api_attempts_prior_runs"] == first["detail_api_attempts"]
    assert saved["posts"][0]["data"]["post_id"] == "-158520732_151"
    assert all(row["checkpoint_state"] == "done" for row in saved["posts"])


def test_transient_video_lookup_failure_remains_retryable_on_resume(tmp_path, monkeypatch):
    surface = _surface(tmp_path / "surface.json", 153,
                       attachments={153: [{"type": "video", "metadata": {"owner_id": -158520732, "id": 953}}]})
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(153,))
    output = tmp_path / "private" / "details.json"
    monkeypatch.setattr("volrota_sync.adapters.vk.time.sleep", lambda _delay: None)
    first_methods = []

    def failing_video(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        first_methods.append(method)
        if method == "video.get":
            raise URLError("simulated temporary video lookup failure")
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 153, "date": 1798761753,
            "post_type": "post", "text": "Header\nBody", "attachments": [
                {"type": "video", "video": {"owner_id": -158520732, "id": 953}},
            ],
        }]}})

    first = _run("http://127.0.0.1:8899", surface, audit, output, transport=failing_video)[0]
    checkpoint = json.loads(output.read_text(encoding="utf-8"))
    assert checkpoint["posts"][0]["checkpoint_state"] == "retryable"
    assert first["run_complete"] is False and first["unprocessed"] == 1

    resumed_methods = []
    player = "https://vk.ru/video_ext.php?oid=-158520732&id=953&autoplay=0"

    def recovered_video(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        resumed_methods.append(method)
        if method == "video.get":
            return Response({"response": {"items": [{
                "owner_id": -158520732, "id": 953, "player": player,
            }]}})
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 153, "date": 1798761753,
            "post_type": "post", "text": "Header\nBody", "attachments": [
                {"type": "video", "video": {"owner_id": -158520732, "id": 953}},
            ],
        }]}})

    second = _run("http://127.0.0.1:8899", surface, audit, output, transport=recovered_video)[0]
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert first_methods == ["wall.getById", "video.get", "video.get", "video.get"]
    assert resumed_methods == ["wall.getById", "video.get"]
    assert second["run_complete"] is True and second["unprocessed"] == 0
    assert saved["posts"][0]["checkpoint_state"] == "done"
    assert saved["posts"][0]["data"]["videos"][0]["embed_url"] == player


def test_checkpoint_refuses_changed_audit_binding_before_vk_call(tmp_path):
    surface = _surface(tmp_path / "surface.json", 161)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(161,))
    output = tmp_path / "private" / "details.json"
    _run("http://127.0.0.1:8899", surface, audit, output,
         transport=lambda request, timeout: Response({"response": {"items": [{
             "owner_id": -158520732, "id": 161, "date": 1798761761,
             "post_type": "post", "text": "Header\nBody", "attachments": [],
         }]}}))
    audit.write_bytes(audit.read_bytes() + b"\n")
    calls = []
    with pytest.raises(ValueError, match="checkpoint binding"):
        _run("http://127.0.0.1:8899", surface, audit, output,
             transport=lambda request, timeout: calls.append(request) or Response({"response": {"items": []}}))
    assert calls == []


def test_cli_returns_nonzero_when_checkpoint_is_incomplete(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("scripts.vk_absent_details.run", lambda *args, **kwargs: {
        "run_complete": False, "incomplete": 1, "unprocessed": 1,
        "budget_mode": "isolated_file_monthly_ledger",
    })
    status = main(["--endpoint", "http://127.0.0.1:8899", "--surface", "surface.json",
                   "--audit", "audit.json", "--output", str(tmp_path / "details.json"),
                   "--experimental-isolated-budget", "--budget-ledger",
                   str(tmp_path / "budget.json")])
    assert status == 2
    assert '"run_complete": false' in capsys.readouterr().out


def test_call_limit_is_counted_and_output_inside_repository_fails_before_network(tmp_path):
    surface = _surface(tmp_path / "surface.json", 71, 72)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(71, 72))
    calls = []

    def transport(request, timeout):
        calls.append(request)
        post_id = int(parse_qs(request.data.decode())["posts"][0].rsplit("_", 1)[1])
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": post_id, "date": 1798761671,
            "post_type": "post", "text": "Header\nBody", "attachments": [],
        }]}})

    output = tmp_path / "private" / "details.json"
    budget = MemoryBudget()
    result = run("http://127.0.0.1:8899", surface, audit, output,
                 persistent_reserve_call=budget.reserve, transport=transport, max_calls=1)
    assert len(calls) == 1
    assert result["detail_api_attempts"] == 1 and result["extracted"] == 1
    assert result["incomplete"] == 1 and result["unprocessed"] == 1 and result["run_complete"] is False
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["posts"][0]["checkpoint_state"] == "done" and saved["posts"][0]["data"] is not None
    assert saved["posts"][1]["checkpoint_state"] == "retryable"
    with pytest.raises(ValueError, match="outside the repository"):
        run("http://127.0.0.1:8899", surface, audit,
            os.path.join(os.path.dirname(__file__), "private.json"), persistent_reserve_call=budget.reserve,
            transport=transport)
    assert len(calls) == 1


def test_persistent_isolated_budget_charges_each_attempt_across_invocations(tmp_path):
    ledger_path = tmp_path / "private" / "budget.json"
    fixed_now = lambda: datetime(2026, 12, 14, tzinfo=timezone.utc)
    first = FileBudgetLedger(ledger_path, limit=2, now=fixed_now)
    second = FileBudgetLedger(ledger_path, limit=2, now=fixed_now)
    first.reserve("wall.getById")
    second.reserve("video.get")
    with pytest.raises(RuntimeError, match="budget exhausted"):
        first.reserve("wall.getById")
    assert json.loads(ledger_path.read_text(encoding="utf-8")) == {
        "version": 1, "months": {"2026-12": {"count": 2, "limit": 2}},
    }
    if os.name == "posix":
        assert ledger_path.stat().st_mode & 0o777 == 0o600


def test_ledger_refuses_limit_change_within_existing_month(tmp_path):
    ledger_path = tmp_path / "private" / "budget.json"
    fixed_now = lambda: datetime(2026, 12, 14, tzinfo=timezone.utc)
    original = FileBudgetLedger(ledger_path, limit=2, now=fixed_now)
    original.reserve("wall.getById")
    increased = FileBudgetLedger(ledger_path, limit=20, now=fixed_now)
    with pytest.raises(ValueError, match="limit mismatch"):
        increased.reserve("wall.getById")
    assert json.loads(ledger_path.read_text(encoding="utf-8"))["months"]["2026-12"] == {
        "count": 1, "limit": 2,
    }


def test_ledger_allows_configured_limit_change_in_new_month(tmp_path):
    ledger_path = tmp_path / "private" / "budget.json"
    december = FileBudgetLedger(ledger_path, limit=2,
                                now=lambda: datetime(2026, 12, 31, tzinfo=timezone.utc))
    january = FileBudgetLedger(ledger_path, limit=5,
                               now=lambda: datetime(2027, 1, 1, tzinfo=timezone.utc))
    december.reserve("wall.getById")
    january.reserve("wall.getById")
    months = json.loads(ledger_path.read_text(encoding="utf-8"))["months"]
    assert months == {"2026-12": {"count": 1, "limit": 2},
                      "2027-01": {"count": 1, "limit": 5}}


def test_ledger_fails_closed_on_existing_lock_and_malformed_file(tmp_path):
    ledger = FileBudgetLedger(tmp_path / "private" / "budget.json", limit=10)
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    ledger.lock_path.write_text("stale", encoding="utf-8")
    with pytest.raises(RuntimeError, match="locked"):
        ledger.reserve("wall.getById")
    ledger.lock_path.unlink()
    ledger.path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid budget ledger"):
        ledger.reserve("wall.getById")


def test_cli_requires_explicit_isolated_budget_mode_and_ledger(tmp_path):
    with pytest.raises(SystemExit):
        main(["--endpoint", "http://127.0.0.1:8899", "--surface", "s.json",
              "--audit", "a.json", "--output", str(tmp_path / "out.json"),
              "--budget-ledger", str(tmp_path / "private" / "budget.json")])
    with pytest.raises(SystemExit):
        main(["--endpoint", "http://127.0.0.1:8899", "--surface", "s.json",
              "--audit", "a.json", "--output", str(tmp_path / "out.json")])


def test_persistent_reservation_occurs_before_every_retried_api_attempt(tmp_path, monkeypatch):
    surface = _surface(tmp_path / "surface.json", 81)
    audit = _audit(tmp_path / "audit.json", surface, unmatched=(81,))
    ledger = FileBudgetLedger(tmp_path / "private" / "budget.json", limit=10)
    monkeypatch.setattr("volrota_sync.adapters.vk.time.sleep", lambda _delay: None)
    transport_calls = []

    def broken_transport(_request, timeout):
        transport_calls.append(timeout)
        raise URLError("private transport details should never be printed")

    output = tmp_path / "private" / "details.json"
    result = run("http://127.0.0.1:8899", surface, audit, output,
                 ledger.reserve, transport=broken_transport)
    ledger_data = json.loads(ledger.path.read_text(encoding="utf-8"))
    assert len(transport_calls) == 3
    assert result["detail_api_attempts"] == 3 and result["incomplete"] == 1
    assert ledger_data["months"][datetime.now(timezone.utc).strftime("%Y-%m")] == {
        "count": 3, "limit": 10,
    }
