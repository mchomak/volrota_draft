import json
from urllib.parse import parse_qs

import pytest
import json as json_module

from scripts.vk_surface_scan import scan, main, run_adapter, _safe_surface, ProxyTransport, validate_endpoint


class Response:
    def __init__(self, value): self.value = value
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, size=-1):
        data = json.dumps(self.value).encode()
        return data if size < 0 else data[:size]


def test_scan_stops_at_target_and_persists_only_surface_metadata(tmp_path):
    items = [
        {"owner_id": -158520732, "id": 22541, "date": 1793750000,
         "text": "private body", "attachments": [{"type": "photo", "photo": {"url": "secret?sig=x"}}]},
        {"owner_id": -158520732, "id": 22540, "date": 1793750060,
         "attachments": [{"type": "video", "video": {"access_key": "secret"}}]},
        {"owner_id": -158520732, "id": 22539, "date": 1},
    ]
    requests = []
    def transport(req, timeout):
        requests.append(parse_qs(req.data.decode()))
        return Response({"response": {"items": items}})
    out = tmp_path / "private" / "scan.json"
    result = scan("http://127.0.0.1:8899", out, transport=transport)
    assert result["complete"] is True
    assert result["target_date"] == 1793750060
    assert [p["id"] for p in result["posts"]] == ["-158520732_22541", "-158520732_22540"]
    assert requests[0]["owner_id"] == ["-158520732"]
    raw = out.read_text()
    assert "private body" in raw and "secret" not in raw and "player" not in raw
    saved = json.loads(raw)
    assert [a["type"] for a in saved["posts"][0]["attachments"]] == ["photo"]
    if out.stat().st_mode & 0o777:
        import os
        if os.name == "posix":
            assert out.stat().st_mode & 0o777 == 0o600


def test_cli_rejects_non_loopback_endpoint(tmp_path):
    with pytest.raises(SystemExit):
        main(["--endpoint", "https://example.com", "--output", str(tmp_path / "out.json")])


@pytest.mark.parametrize("endpoint", [
    "http://127.0.0.1:8899@attacker.example",
    "http://user@127.0.0.1:8899",
    "http://127.0.0.1:8899/path",
    "http://127.0.0.1:8899/?x=1",
    "http://127.0.0.1:8899/#frag",
    "http://127.0.0.1",
    "http://127.0.0.1:0",
    "http://127.0.0.1:65536",
    "http://127.0.0.1:notaport",
    "http://127.0.0.2:8899",
    "http://localhost.evil:8899",
    "https://127.0.0.1:8899",
    "http://[::1]:8899/",
])
def test_endpoint_validation_rejects_noncanonical_or_unsafe_urls(endpoint):
    with pytest.raises(ValueError):
        validate_endpoint(endpoint)
    with pytest.raises(ValueError):
        ProxyTransport(endpoint, transport=lambda *a, **k: pytest.fail("must not make a request"))


@pytest.mark.parametrize("endpoint", ["http://127.0.0.1:8899", "http://localhost:8899", "http://[::1]:8899"])
def test_endpoint_validation_accepts_literal_loopback(endpoint):
    assert validate_endpoint(endpoint) == endpoint


def test_real_adapter_runs_through_filtered_proxy_and_persists_safe_surface(tmp_path):
    calls = []
    item = {"owner_id": -158520732, "id": 22540, "date": 1793750060,
            "text": "full surface text", "attachments": [
                {"type": "photo", "photo": {"owner_id": -158520732, "id": 71,
                 "access_key": "private", "sizes": [{"url": "https://cdn/x?sig=private", "width": 10, "height": 10}]}}]}
    def fake(req, timeout):
        fields = parse_qs(req.data.decode())
        calls.append(fields)
        return Response({"response": {"count": 1, "items": [item]}})
    out = tmp_path / "scan.json"
    counts = run_adapter("http://127.0.0.1:8899", out, fake)
    saved = json.loads(out.read_text())
    assert counts["api_calls"] == 2 and counts["target_date"] == 1793750060
    assert "access_token" not in calls[0]
    assert saved["posts"][0]["text"] == "full surface text"
    assert saved["posts"][0]["attachments"][0]["type"] == "photo"
    assert "private" not in out.read_text()


def test_adapter_fails_closed_when_anchor_missing(tmp_path):
    def fake(req, timeout):
        return Response({"response": {"count": 0, "items": []}})
    with pytest.raises(RuntimeError, match="anchor"):
        run_adapter("http://127.0.0.1:8899", tmp_path / "no.json", fake)
    assert not (tmp_path / "no.json").exists()


def test_failed_adapter_scan_emits_only_safe_diagnostic(tmp_path, capsys):
    def fake(req, timeout):
        return Response({"response": {"count": 0, "items": []}})
    with pytest.raises(RuntimeError):
        run_adapter("http://127.0.0.1:8899", tmp_path / "no.json", fake)
    diagnostic = json_module.loads(capsys.readouterr().err)
    assert set(diagnostic) == {"stop_status", "reason", "api_calls", "post_count", "anchor_observed", "diagnostics"}
    assert diagnostic["api_calls"] > 0 and diagnostic["anchor_observed"] is False
    assert not (tmp_path / "no.json").exists()


def test_surface_contains_only_posts_confirmed_by_scan_result():
    class Adapter:
        raw_posts = {
            "vk:-158520732_22542": {"id": 22542, "date": 100, "text": "same second newer"},
            "vk:-158520732_22541": {"id": 22541, "date": 99, "text": "before boundary"},
            "vk:-158520732_22540": {"id": 22540, "date": 100, "text": "anchor"},
            "vk:-158520732_22539": {"id": 22539, "date": 100, "text": "same second older"},
            "vk:-158520732_22538": {"id": 22538, "date": 101, "text": "pinned", "is_pinned": 1},
        }
    rows = _safe_surface(Adapter(), ("vk:-158520732_22542", "vk:-158520732_22541",
                                     "vk:-158520732_22540", "vk:-158520732_22539",
                                     "vk:-158520732_22538"))
    assert [row["id"] for row in rows] == ["vk:-158520732_22542", "vk:-158520732_22540"]


def test_surface_refuses_missing_confirmed_raw_post():
    class Adapter:
        raw_posts = {}
    with pytest.raises(RuntimeError, match="surface missing"):
        _safe_surface(Adapter(), ("vk:-158520732_22540",))
