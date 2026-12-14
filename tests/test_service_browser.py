from unittest.mock import MagicMock, patch

import pytest

from volrota_sync.config import Settings


def test_context_closes_after_failure_and_preserves_service_profile(tmp_path):
    from volrota_sync.browser import browser_page
    settings = Settings("unused", None, browser_profile_dir=tmp_path)
    with patch("playwright.sync_api.sync_playwright") as driver:
        chromium = driver.return_value.__enter__.return_value.chromium
        context = chromium.launch_persistent_context.return_value
        context.pages = []
        with pytest.raises(RuntimeError):
            with browser_page(settings, "vk") as page:
                assert page is context.new_page.return_value
                raise RuntimeError("extraction failure")
        args = chromium.launch_persistent_context.call_args.kwargs
        assert args["headless"] is True
        assert args["user_data_dir"] == str(tmp_path / "vk")
        assert args["timezone_id"] == settings.sync_timezone
        context.close.assert_called_once()
        driver.return_value.__exit__.assert_called_once()


def test_auth_redirect_and_visible_challenge_stop_even_with_profile_menu():
    from volrota_sync.browser import vk_access
    page = MagicMock()
    page.url = "https://vk.ru/login"
    assert vk_access(page) == "auth_required"
    page.url = "https://vk.ru/volrota"
    page.locator.return_value.first.is_visible.return_value = True
    assert vk_access(page) == "auth_required"


def test_public_vk_feed_does_not_require_profile_menu():
    from volrota_sync.browser import CHALLENGE, vk_access
    page = MagicMock(url='https://vk.ru/volrota')
    page.locator.return_value.first.is_visible.return_value = False
    assert vk_access(page) == 'ok'
    page.locator.assert_called_with(CHALLENGE)


def test_public_authorization_waits_for_real_feed_without_profile(monkeypatch, tmp_path):
    from contextlib import contextmanager
    import volrota_sync.browser as browser
    page = MagicMock(url='https://vk.ru/volrota')
    page.goto.return_value.status = 200
    page.locator.return_value.first.is_visible.return_value = False
    page.evaluate.side_effect = [[], [], [{'id': '-158520732_7'}]]
    @contextmanager
    def fake_page(*args, **kwargs):
        yield page
    monkeypatch.setattr(browser, 'browser_page', fake_page)
    settings = Settings('unused', None, browser_profile_dir=tmp_path)
    assert browser.check_authorization(settings, 'vk') == 'ok'
    assert page.wait_for_timeout.call_count == 2


def test_public_authorization_does_not_accept_unloaded_http_200(monkeypatch, tmp_path):
    from contextlib import contextmanager
    import volrota_sync.browser as browser
    page = MagicMock(url='https://vk.ru/volrota')
    page.goto.return_value.status = 200
    page.locator.return_value.first.is_visible.return_value = False
    page.evaluate.return_value = []
    clock = [0.0]
    page.wait_for_timeout.side_effect = lambda ms: clock.__setitem__(0, clock[0] + ms / 1000)
    @contextmanager
    def fake_page(*args, **kwargs):
        yield page
    monkeypatch.setattr(browser, 'browser_page', fake_page)
    monkeypatch.setattr(browser, 'monotonic', lambda: clock[0])
    settings = Settings('unused', None, browser_profile_dir=tmp_path)
    assert browser.check_authorization(settings, 'vk') == 'access_restricted'
    assert clock[0] == 30


def test_public_authorization_challenge_stops_even_with_feed(monkeypatch, tmp_path):
    from contextlib import contextmanager
    import volrota_sync.browser as browser
    page = MagicMock(url='https://vk.ru/volrota')
    page.goto.return_value.status = 200
    page.locator.return_value.first.is_visible.return_value = True
    page.evaluate.return_value = [{'id': '-158520732_7'}]
    @contextmanager
    def fake_page(*args, **kwargs):
        yield page
    monkeypatch.setattr(browser, 'browser_page', fake_page)
    settings = Settings('unused', None, browser_profile_dir=tmp_path)
    assert browser.check_authorization(settings, 'vk') == 'auth_required'
    page.evaluate.assert_not_called()


def test_public_authorization_rejects_unexpected_community_redirect(monkeypatch, tmp_path):
    from contextlib import contextmanager
    import volrota_sync.browser as browser
    page = MagicMock(url='https://vk.ru/other')
    page.goto.return_value.status = 200
    page.locator.return_value.first.is_visible.return_value = False
    page.evaluate.return_value = [{'id': '-158520732_7'}]
    @contextmanager
    def fake_page(*args, **kwargs):
        yield page
    monkeypatch.setattr(browser, 'browser_page', fake_page)
    settings = Settings('unused', None, browser_profile_dir=tmp_path)
    assert browser.check_authorization(settings, 'vk') == 'access_restricted'


def test_wordpress_authorization_still_requires_admin_bar(monkeypatch, tmp_path):
    from contextlib import contextmanager
    import volrota_sync.browser as browser
    page = MagicMock(url='https://volrota.ru/wp-admin/index.php')
    page.goto.return_value.status = 200
    page.locator.return_value.is_visible.return_value = False
    page.locator.return_value.first.is_visible.return_value = False
    @contextmanager
    def fake_page(*args, **kwargs):
        yield page
    monkeypatch.setattr(browser, 'browser_page', fake_page)
    settings = Settings('unused', None, browser_profile_dir=tmp_path)
    assert browser.check_authorization(settings, 'wordpress') == 'auth_required'
