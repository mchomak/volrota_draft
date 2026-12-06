import tempfile
import subprocess
import shutil
import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from pathlib import Path
from datetime import date
from legacy import volrota_bulk_v12 as bulk


class V12Tests(unittest.TestCase):
    def test_video_validation_requires_each_expected_embed(self):
        data = {'videos': [{'embed_url_candidate': 'https://vk.com/video_ext.php?oid=-1&id=2'}]}
        bulk.verify_video_embeds('<iframe src="https://vk.com/video_ext.php?oid=-1&amp;id=2"></iframe>', data)
        with self.assertRaises(RuntimeError):
            bulk.verify_video_embeds('<p>missing</p>', data)

    def test_cached_media_must_exist_before_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {'photos': [{'download_status': 'downloaded', 'downloaded_file': str(Path(tmp) / 'missing.jpg')}]}
            with self.assertRaises(RuntimeError):
                bulk.cached_photo_paths(data)

    def test_import_allows_unread_posts_to_be_reported(self):
        state = bulk.make_state(date(2026, 1, 1), date(2026, 1, 2))
        state['scan_complete'] = True
        state['items']['-158520732_1'] = {'id': '-158520732_1', 'status': 'pending'}
        bulk.require_extraction_complete(state)

    def test_extraction_resumes_pending_without_reprocessing_ready(self):
        start, end = date(2026, 1, 1), date(2026, 1, 2)
        state = bulk.make_state(start, end)
        state['scan_complete'] = True
        state['items'] = {
            '-158520732_1': {'id': '-158520732_1', 'url': 'one', 'status': 'ready', 'data': {'title': 'kept'}},
            '-158520732_2': {'id': '-158520732_2', 'url': 'two', 'status': 'pending'},
        }
        calls = []
        page = SimpleNamespace(route=lambda *a: None, goto=lambda url, **k: calls.append(url), wait_for_timeout=lambda n: None)
        context = SimpleNamespace(new_page=lambda: page, close=lambda: None)
        class Playwright:
            def __enter__(self): return self
            def __exit__(self, *args): pass
        data = {'published_at': '2026-01-01T12:00:00', 'title': 'two', 'hashtags': [], 'photos': [], 'videos': [], 'post_id': '-158520732_2'}
        v = SimpleNamespace(sync_playwright=Playwright, block_media_request=None, snapshot_post=lambda *a: dict(data))
        with tempfile.TemporaryDirectory() as tmp, patch.object(bulk, 'launch', return_value=context), patch.object(bulk, 'classify', return_value=('ready', '')):
            bulk.extract(v, Path(tmp), state, start, end)
            self.assertEqual(calls, ['two'])
            self.assertEqual(state['items']['-158520732_1']['data']['title'], 'kept')
            self.assertEqual(state['items']['-158520732_2']['data']['title'], 'two')
            self.assertEqual(state['items']['-158520732_2']['status'], 'ready')
            self.assertTrue((Path(tmp) / 'state.json').is_file())

    def test_uncertain_wordpress_operation_blocks_automatic_retry(self):
        state = {'items': {'-158520732_1': {'id': '-158520732_1', 'status': 'wp_uncertain', 'title': 'Post'}}}
        with self.assertRaises(RuntimeError):
            bulk.recovery_item(state, None)

    def test_missing_video_or_unexpected_frame_is_rejected(self):
        data = {'videos': []}
        with self.assertRaises(RuntimeError):
            bulk.verify_video_embeds('<iframe src="https://example.com"></iframe>', data)

    def test_extraction_failure_remains_pending_for_retry(self):
        start, end = date(2026, 1, 1), date(2026, 1, 2)
        state = bulk.make_state(start, end); state['scan_complete'] = True
        state['items'] = {'-158520732_3': {'id': '-158520732_3', 'url': 'bad', 'status': 'pending'}}
        def fail(*args, **kwargs): raise RuntimeError('offline')
        page = SimpleNamespace(route=lambda *a: None, goto=fail)
        context = SimpleNamespace(new_page=lambda: page, close=lambda: None)
        class Playwright:
            def __enter__(self): return self
            def __exit__(self, *args): pass
        v = SimpleNamespace(sync_playwright=Playwright, block_media_request=None)
        with tempfile.TemporaryDirectory() as tmp, patch.object(bulk, 'launch', return_value=context):
            self.assertEqual(bulk.extract(v, Path(tmp), state, start, end), 0)
            self.assertEqual(state['items']['-158520732_3']['status'], 'failed_vk')
            self.assertIn('offline', state['items']['-158520732_3']['reason'])
            self.assertTrue((Path(tmp) / '-158520732_3_vk_traceback.txt').is_file())

    def test_normalized_body_ignores_iframe_fallback_text(self):
        html = '<iframe src="https://vk.com/video_ext.php?oid=-1&amp;id=2">fallback</iframe><p>Actual post</p>'
        self.assertEqual(bulk.normalized_body(html), 'Actual post')

    def test_duplicate_search_finds_later_page(self):
        page = DuplicatePage([{'titles': ['Other'], 'current': '1', 'total': '2', 'next': '?s=Post&post_type=post&post_status=all&paged=2'}, {'titles': ['Post'], 'current': '2', 'total': '2', 'next': None}])
        with self.assertRaises(bulk.DuplicateTitle):
            bulk.check_duplicate_title(SimpleNamespace(SITE='https://volrota.ru', require_admin=lambda page: None), page, 'Post')

    def test_duplicate_search_rejects_broken_pagination(self):
        page = DuplicatePage([{'titles': [], 'current': '1', 'total': '2', 'next': None}])
        with self.assertRaises(RuntimeError):
            bulk.check_duplicate_title(SimpleNamespace(SITE='https://volrota.ru', require_admin=lambda page: None), page, 'Post')

    def test_wordpress_empty_search_has_zero_pages(self):
        page = DuplicatePage([{'titles': [], 'current': '1', 'total': '0', 'next': '?paged=0', 'no_items': True}])
        bulk.check_duplicate_title(SimpleNamespace(SITE='https://volrota.ru', require_admin=lambda page: None), page, 'Post')

    def test_mixed_known_video_and_unknown_clip_is_reviewed(self):
        markers = [{'values': ['-1_2'], 'clip': False}, {'values': [], 'clip': True}]
        videos = [{'owner_id': -1, 'media_id': 2}]
        self.assertFalse(bulk.video_markers_match(markers, videos))
        self.assertTrue(bulk.video_markers_match(markers[:1], videos))
        self.assertFalse(bulk.video_markers_match([{'values': [], 'clip': False}], videos))

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for JavaScript execution')
    def test_video_marker_javascript_executes_and_detects_clip(self):
        harness = r"""
const source = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const videoScript = require('vm').runInNewContext('(' + source + ')');
const node = {attributes: [{name: 'aria-label', value: '\u043a\u043b\u0438\u043f'}],
  querySelectorAll: () => [], getAttribute: () => null};
const result = videoScript({querySelectorAll: () => [node]});
if (result.length !== 1 || result[0].clip !== true) process.exit(3);
"""
        result = subprocess.run(['node', '-e', harness], input=json.dumps(bulk.VIDEO_JS), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required for JavaScript execution')
    def test_duplicate_snapshot_javascript_executes(self):
        harness = r"""
const source = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const nav = {querySelector: selector => ({'.current-page': {value: '1'},
  '.total-pages': {textContent: '2'}, 'a.next-page': {getAttribute: () => '?paged=2'}}[selector] || null)};
const document = {querySelector: selector => ({'#post-search-input': {value: 'Post'},
  '.tablenav.top .tablenav-pages': nav}[selector] || null),
  querySelectorAll: () => [{textContent: 'Post'}]};
const fn = require('vm').runInNewContext('(' + source + ')', {document});
const result = fn();
if (JSON.stringify(result) !== JSON.stringify({search:'Post',titles:['Post'],current:'1',total:'2',next:'?paged=2',no_items:false})) process.exit(3);
"""
        result = subprocess.run(['node', '-e', harness], input=json.dumps(bulk.DUPLICATE_SNAPSHOT_JS), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

class DuplicatePage:
    def __init__(self, snapshots): self.snapshots = snapshots; self.index = -1
    def goto(self, url, **kwargs): self.url = url; self.index += 1
    def locator(self, selector): return SimpleNamespace(wait_for=lambda **kwargs: None)
    def evaluate(self, script): return {'search': 'Post', **self.snapshots[self.index]}
