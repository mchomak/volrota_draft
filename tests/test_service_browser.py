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
