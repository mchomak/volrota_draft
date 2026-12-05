import unittest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent / "scripts"))
import headless_probe as probe


class ProbeSafetyTests(unittest.TestCase):
    def test_only_exact_vk_post_from_owner_is_accepted(self):
        self.assertEqual(probe.vk_post_id('https://vk.ru/wall-158520732_123'), '-158520732_123')
        for url in ('http://vk.ru/wall-158520732_123', 'https://vk.ru.evil/wall-158520732_123',
                    'https://vk.ru/wall-123_123', 'https://vk.ru/wall-158520732_123?token=secret'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                probe.vk_post_id(url)

    def test_wp_target_is_exact_origin(self):
        self.assertEqual(probe.wp_target('https://volrota.ru/'), 'https://volrota.ru')
        for url in ('https://volrota.ru.evil', 'http://volrota.ru', 'https://volrota.ru:444',
                    'https://user@volrota.ru', 'https://volrota.ru/wp-admin'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                probe.wp_target(url)

    def test_write_and_non_read_methods_are_blocked(self):
        class Route:
            def __init__(self): self.decision = None
            def abort(self): self.decision = 'abort'
            def continue_(self): self.decision = 'continue'
        class Request:
            def __init__(self, method):
                self.method = method
                self.url = 'https://vk.ru/'
        for method, expected in [('POST', 'abort'), ('PUT', 'abort'), ('DELETE', 'abort'), ('GET', 'continue')]:
            route = Route()
            probe.read_only_route(route, Request(method))
            self.assertEqual(route.decision, expected)

    def test_e2e_never_launches_browser_even_with_permission(self):
        self.assertEqual(probe.main(['--stage', 'e2e', '--allow-write', '--post-url',
                                     'https://vk.ru/wall-158520732_123', '--wp-target',
                                     'https://volrota.ru']), 2)


import contextlib
import io
from unittest.mock import patch


class ProbeFailureTests(unittest.TestCase):
    def test_vk_missing_container_explains_uncertainty_without_leaking_diagnostics(self):
        class Legacy:
            @staticmethod
            def snapshot_post(page, target, post_id):
                raise RuntimeError('Не удалось однозначно определить контейнер VK: PRIVATE_TOKEN')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = probe.snapshot_vk_post(Legacy, object(), 'https://vk.ru/wall-158520732_123', '-158520732_123')
        self.assertIsNone(result)
        self.assertIn('VK post container', out.getvalue())
        self.assertIn('authentication', out.getvalue())
        self.assertIn('blocked requests', out.getvalue())
        self.assertNotIn('PRIVATE_TOKEN', out.getvalue())

    def test_wp_read_and_verify_are_blocked_before_browser_import(self):
        for stage in ('wp-read', 'verify'):
            out = io.StringIO()
            with self.subTest(stage=stage), patch.dict(sys.modules, {'playwright.sync_api': None}), contextlib.redirect_stdout(out):
                result = probe.main(['--stage', stage, '--wp-target', 'https://volrota.ru',
                                     '--wp-post-id', '1', '--profile', str(Path.home() / 'probe-profile')])
            self.assertEqual(result, 2)
            self.assertIn('BLOCKED', out.getvalue())
            self.assertIn('edit lock', out.getvalue())


if __name__ == '__main__':
    unittest.main()
