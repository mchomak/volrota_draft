import json
from urllib.parse import parse_qs

import pytest

from scripts.vk_video_diagnostic import main, run


class Response:
    def __init__(self, value, status=200):
        self.value = value
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return json.dumps(self.value).encode()


def test_diagnostic_reads_one_wall_and_video_and_prints_only_redacted_summary(tmp_path, capsys):
    secret = "SecretKey123"
    requests = []

    def transport(request, timeout):
        fields = parse_qs(request.data.decode())
        method = request.full_url.rsplit("/", 1)[-1]
        requests.append((method, fields))
        if method == "wall.getById":
            return Response({"response": {"items": [{
                "owner_id": -158520732, "id": 71, "attachments": [{"type": "video", "video": {
                    "owner_id": -158520732, "id": 901, "access_key": secret,
                    "content_restricted": True,
                }}],
            }]}})
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 901,
            "player": "https://vk.ru/video_ext.php?oid=-158520732&id=901&autoplay=0&hash=hidden",
        }]}})

    report = run("http://127.0.0.1:8899", "-158520732_71", lambda _method: None,
                 transport=transport)
    printed = json.dumps(report)
    assert [method for method, _ in requests] == ["wall.getById", "video.get"]
    assert requests[1][1]["videos"] == [f"-158520732_901_{secret}"]
    assert secret not in printed and "hidden" not in printed
    assert report["video_count"] == 1
    assert report["videos"][0]["player_present"] is True
    assert report["videos"][0]["player"]["query_names"] == ["oid", "id", "autoplay", "hash"]
    assert report["videos"][0]["player"]["identity_matches"] is True


def test_cli_requires_explicit_isolated_ledger(tmp_path):
    with pytest.raises(SystemExit):
        main(["--endpoint", "http://127.0.0.1:8899", "--post-id", "-158520732_71"])


def test_invalid_access_key_is_summarized_without_video_request_or_value():
    secret = "bad key!"
    calls = []

    def transport(request, timeout):
        method = request.full_url.rsplit("/", 1)[-1]
        calls.append(method)
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 71, "attachments": [{"type": "video", "video": {
                "owner_id": -158520732, "id": 901, "access_key": secret,
            }}],
        }]}})

    report = run("http://127.0.0.1:8899", "-158520732_71", lambda _method: None,
                 transport=transport)
    assert calls == ["wall.getById"]
    assert report["videos"][0]["access_key"] == {
        "allowlist": "rejected", "character_classes": "alpha+other", "length": len(secret),
    }
    assert secret not in json.dumps(report)


def test_wrong_owner_fails_before_transport():
    calls = []
    with pytest.raises(ValueError, match="configured VK owner"):
        run("http://127.0.0.1:8899", "-12345_71", lambda _method: None,
            transport=lambda *args, **kwargs: calls.append(args))
    assert calls == []


def test_raw_player_is_redacted_and_can_be_inspected_without_video_lookup():
    raw_player = "https://vk.ru/video_ext.php?oid=-158520732&id=901&hash=private"
    calls = []

    def transport(request, timeout):
        calls.append(request.full_url.rsplit("/", 1)[-1])
        return Response({"response": {"items": [{
            "owner_id": -158520732, "id": 71, "attachments": [{"type": "video", "video": {
                "owner_id": -158520732, "id": 901, "player": raw_player,
            }}],
        }]}})

    report = run("http://127.0.0.1:8899", "-158520732_71", lambda _method: None,
                 transport=transport)
    item = report["videos"][0]
    assert calls == ["wall.getById", "video.get"]
    assert item["raw_player_present"] is True
    assert item["raw_player"] == {
        "scheme": "https", "host": "vk.ru", "path": "/video_ext.php",
        "query_names": ["oid", "id", "hash"], "identity_matches": True,
    }
    assert "private" not in json.dumps(report)
