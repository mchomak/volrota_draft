"""Read-only WordPress comparison against a protected VK surface snapshot."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qsl, urlsplit

from volrota_sync.adapters.wordpress import WordPressAdapter, _comparison_text
from volrota_sync.adapters.wordpress import _STATUSES

KEY = re.compile(r"vk:-[1-9][0-9]*_[1-9][0-9]*\Z")


class LoginDiagnosticError(RuntimeError):
    def __init__(self, diagnostics):
        self.diagnostics = {key: diagnostics[key] for key in
                            ('path', 'login_form', 'captcha', 'mfa', 'login_error', 'login_error_flags',
                             'blocked_routes', 'login_open', 'login_posts')}
        super().__init__('WordPress login stopped')


class NetworkGuard:
    def __init__(self, origin):
        parts = urlsplit(origin)
        if parts.scheme != 'https' or parts.hostname != 'volrota.ru' or parts.port not in (None, 443) or parts.path not in ('', '/'):
            raise ValueError('network guard requires trusted WordPress origin')
        self.origin = origin.rstrip('/')
        self.login_open = True
        self.login_posts = 0
        self.blocked = 0

    def __call__(self, route):
        req = route.request
        method = req.method.upper()
        parts = urlsplit(req.url)
        same = f'{parts.scheme}://{parts.netloc}' == self.origin
        login = same and parts.path == '/wp-login.php'
        if method in ('GET', 'HEAD'):
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            path = parts.path
            safe = False
            if same and method == 'GET':
                safe = (path == '/wp-login.php' and not query)
                safe |= path in ('/wp-admin/', '/wp-admin/index.php') and 'action' not in query
                safe |= path == '/wp-admin/admin-ajax.php' and query == {'action': 'rest-nonce'}
                if path == '/wp-json/wp/v2/users/me':
                    safe = set(query) <= {'context'} and query.get('context') == 'edit'
                if path == '/wp-json/wp/v2/posts':
                    safe = (set(query) <= {'context', 'status', '_fields', 'page', 'per_page', 'orderby', 'order'}
                            and query.get('context') == 'edit' and query.get('status') in _STATUSES)
            if safe:
                route.continue_()
            else:
                route.abort()
                self.blocked += 1
            return
        if method == 'POST' and login and self.login_open and self.login_posts == 0:
            self.login_posts += 1
            route.continue_()
            return
        route.abort()
        self.blocked += 1


def login_diagnostics(page, guard):
    parts = urlsplit(page.url)
    error = page.locator('#login_error')
    error_present = error.count() > 0
    error_text = error.inner_text().casefold() if error_present else ''
    flags = {
        'invalid_password': any(s in error_text for s in ('incorrect password', 'wrong password', 'неверный пароль', 'неправильный пароль')),
        'unknown_login': any(s in error_text for s in ('unknown username', 'invalid username', 'неизвестный логин', 'пользователь не найден')),
        'cookies_blocked': any(s in error_text for s in ('cookies are blocked', 'cookies are disabled', 'cookies отключены', 'cookies заблокированы', 'файлы cookie')),
        'captcha_or_limit': any(s in error_text for s in ('captcha', 'требуется проверка', 'слишком много попыток', 'too many attempts', 'rate limit')),
        'two_factor': any(s in error_text for s in ('two-factor', 'two factor', '2fa', 'одноразовый код', 'двухфактор')),
    }
    flags['other'] = error_present and not any(flags.values())
    return {
        'path': parts.path or '/',
        'login_form': page.locator('#user_login').count() > 0,
        'captcha': (page.locator('input[name*="captcha" i], iframe[src*="captcha" i]').count() > 0),
        'mfa': (page.locator('input[autocomplete="one-time-code"], input[name*="otp" i], input[name*="2fa" i]').count() > 0),
        'login_error': error_present,
        'login_error_flags': flags,
        'blocked_routes': guard.blocked,
        'login_open': guard.login_open,
        'login_posts': guard.login_posts,
    }


def login_failed(diagnostics):
    return diagnostics['login_form'] or diagnostics['captcha'] or diagnostics['mfa'] or diagnostics['login_error']


def report_login_failure(exc, stream=None):
    import io
    stream = stream or sys.stderr
    print('audit failed: login ' + json.dumps(exc.diagnostics, sort_keys=True), file=stream)
    raise SystemExit(1)


def load_snapshot(path):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    if data.get('complete') is not True or not isinstance(data.get('posts'), list):
        raise ValueError('incomplete VK snapshot')
    anchor = data.get('target_id')
    if isinstance(anchor, str) and anchor.startswith('vk:'):
        anchor = anchor[3:]
    anchor_key = 'vk:' + anchor if isinstance(anchor, str) else None
    rows = []
    for p in data['posts']:
        if not isinstance(p, dict) or not isinstance(p.get('id'), str):
            continue
        raw_id = p['id'][3:] if p['id'].startswith('vk:') else p['id']
        if KEY.fullmatch('vk:' + raw_id):
            rows.append({**p, 'id': raw_id})
    anchor_rows = [p for p in rows if p['id'] == anchor]
    if len(anchor_rows) != 1:
        raise ValueError('VK anchor missing from snapshot')
    anchor_row = anchor_rows[0]
    anchor_date = anchor_row.get('date', data.get('target_date'))
    if not isinstance(anchor_date, (int, float)):
        raise ValueError('VK anchor timestamp missing')
    # Real snapshots carry a timestamp per row; reject incomplete timestamps rather than
    # silently treating older content as absent. Legacy fixtures without timestamps
    # retain the snapshot's through-anchor ordering contract.
    if all(isinstance(p.get('date'), (int, float)) for p in rows):
        rows = [p for p in rows if p['date'] >= anchor_date]
    else:
        rows = rows[:next(i for i, p in enumerate(rows) if p['id'] == anchor) + 1]
    return rows, anchor_date


def classify(posts, wp_rows):
    out = {'unmatched': [], 'uncertain': [], 'published': [], 'draft': [], 'other_status': []}
    findings = []
    for source in posts:
        source_id = source['id'][3:] if source['id'].startswith('vk:') else source['id']
        key, body = 'vk:' + source_id, str(source.get('text') or '')
        title = body.splitlines()[0][:200] if body else ''
        exact_hits, legacy_hits, exact_legacy_hits = [], [], []
        unclear = False
        for row in wp_rows:
            content = row.get('content', {}).get('raw', '')
            heading = row.get('title', {}).get('raw', '')
            markers = re.findall(r'<!--\s*volrota-vk-source:\s*(vk:-[1-9][0-9]*_[1-9][0-9]*|-[1-9][0-9]*_[1-9][0-9]*)\s*-->', content)
            markers = ['vk:' + m if not m.startswith('vk:') else m for m in markers]
            links = re.findall(r'https?://(?:www\.)?vk\.(?:com|ru)/wall(-[1-9][0-9]*_[1-9][0-9]*)(?=$|[/?#\s\"\'<>])', content, flags=re.IGNORECASE)
            if key in markers or source_id in links:
                exact_hits.append(row)
            elif title and heading and (title.casefold() in heading.casefold() or heading.casefold() in title.casefold()):
                try:
                    text_match = bool(body.strip()) and _comparison_text(body) == _comparison_text(content)
                    title_match = _comparison_text(title) == _comparison_text(heading)
                except Exception:
                    text_match = title_match = False
                # Require enough non-whitespace source text to reduce collisions
                # from short or templated notices.
                substantial = len(_comparison_text(body).replace(' ', '')) >= 80
                (exact_legacy_hits if text_match and title_match and substantial else legacy_hits).append(row)
            elif body and content and (body[:100] in content or content[:100] in body):
                unclear = True
        findings.append((source_id, exact_hits, legacy_hits, exact_legacy_hits, unclear))

    # A legacy WP row can resemble multiple source posts. Do not assign identity
    # until uniqueness is established across the full source snapshot.
    legacy_claims = {}
    for source_id, _, legacy, exact_legacy, _ in findings:
        for row in legacy + exact_legacy:
            legacy_claims.setdefault(row.get('id'), set()).add(source_id)

    for source_id, exact_hits, legacy_hits, exact_legacy_hits, unclear in findings:
        if len(exact_hits) == 1 and not legacy_hits and not exact_legacy_hits:
            status = exact_hits[0].get('status')
            category = 'published' if status == 'publish' else 'draft' if status == 'draft' else 'other_status'
            out[category].append({'vk_id': source_id, 'wp_id': exact_hits[0].get('id'), 'status': status, 'evidence': 'vk_identity'})
        elif (len(exact_legacy_hits) == 1 and not exact_hits and not legacy_hits and not unclear
              and len(legacy_claims.get(exact_legacy_hits[0].get('id'), ())) == 1):
            row = exact_legacy_hits[0]
            status = row.get('status')
            category = 'published' if status == 'publish' else 'draft' if status == 'draft' else 'other_status'
            out[category].append({'vk_id': source_id, 'wp_id': row.get('id'), 'status': status, 'evidence': 'exact_normalized_title_and_full_text'})
        elif exact_hits or exact_legacy_hits or legacy_hits or unclear:
            out['uncertain'].append({'vk_id': source_id})
        else:
            out['unmatched'].append({'vk_id': source_id})
    return out


def _inventory_pass(adapter, nonce):
    rows = []
    for status in _STATUSES:
        rows.extend(adapter._collection('posts', nonce, status=status, context='edit',
                                        _fields='id,status,title.raw,content.raw,date'))
    identities = [(row.get('id'), row.get('status')) for row in rows]
    if len(identities) != len(set(identities)):
        raise RuntimeError('duplicate WordPress inventory identity')
    return rows


def _inventory_fingerprint(rows):
    fields = []
    for row in rows:
        fields.append({'id': row.get('id'), 'status': row.get('status'),
                       'title': row.get('title', {}).get('raw'),
                       'content': row.get('content', {}).get('raw')})
    fields.sort(key=lambda item: (item['status'] or '', item['id'] or 0))
    return json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def stable_inventory(adapter, nonce):
    first = _inventory_pass(adapter, nonce)
    second = _inventory_pass(adapter, nonce)
    if _inventory_fingerprint(first) != _inventory_fingerprint(second):
        raise RuntimeError('WordPress inventory changed between read passes')
    return second


def run(snapshot, output, site='https://volrota.ru', playwright_factory=None):
    username, password = os.environ.get('word_press_login'), os.environ.get('word_press_password')
    if not username or not password:
        raise RuntimeError('WordPress credentials missing from environment')
    posts, anchor_date = load_snapshot(snapshot)
    if playwright_factory is None:
        from playwright.sync_api import sync_playwright
        playwright_factory = sync_playwright
    origin = urlsplit(site)
    if origin.scheme != 'https' or origin.hostname != 'volrota.ru' or origin.port not in (None, 443) or origin.path not in ('', '/') or origin.username or origin.password:
        raise ValueError('site must be the trusted WordPress origin')
    base = f'{origin.scheme}://{origin.netloc}'
    guard = NetworkGuard(base)
    with playwright_factory() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context()
        try:
            context.route('**/*', guard)
            page = context.new_page()
            page.goto(base + '/wp-login.php', wait_until='domcontentloaded')
            page.locator('#user_login').fill(username)
            page.locator('#user_pass').fill(password)
            try:
                with page.expect_navigation(wait_until='domcontentloaded', timeout=15000):
                    page.locator('#wp-submit').click()
            except Exception:
                # Login form rejection can occur without a document navigation.
                pass
            guard.login_open = False
            diagnostics = login_diagnostics(page, guard)
            if login_failed(diagnostics):
                raise LoginDiagnosticError(diagnostics)
            adapter = WordPressAdapter(page=page, site=base)
            nonce = adapter._session()
            inventory = stable_inventory(adapter, nonce)
            report = classify(posts, inventory)
            snapshot_meta = snapshot_manifest(snapshot, posts, anchor_date)
            report.update(snapshot_meta)
            report.update({'search_limitations': ['all adapter statuses searched: ' + ','.join(_STATUSES),
                                                  'auto-draft is not included in adapter status inventory',
                                                  'title/body legacy matching is heuristic']})
            _write_private(output, report)
            return {k: len(report[k]) for k in ('published', 'draft', 'other_status', 'unmatched', 'uncertain')}
        finally:
            context.close()
            browser.close()


def _write_private(path, value):
    target = Path(path).expanduser().resolve(); target.parent.mkdir(parents=True, exist_ok=True)
    repo = Path(__file__).resolve().parent.parent
    try:
        target.relative_to(repo)
    except ValueError:
        pass
    else:
        raise ValueError('report output must be outside repository')
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if hasattr(os, 'fchmod'):
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f: json.dump(value, f, ensure_ascii=False, indent=2)
    if not hasattr(os, 'fchmod'):
        os.chmod(target, 0o600)


def snapshot_manifest(path, posts, anchor_date):
    raw = Path(path).read_bytes()
    data = json.loads(raw)
    target_id = data.get('target_id')
    if isinstance(target_id, str) and target_id.startswith('vk:'):
        target_id = target_id[3:]
    if not isinstance(target_id, str) or not KEY.fullmatch('vk:' + target_id):
        raise ValueError('invalid snapshot target identity')
    return {'snapshot_sha256': hashlib.sha256(raw).hexdigest(), 'target_id': target_id,
            'target_date': anchor_date, 'snapshot_count': len(posts), 'complete': True}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--snapshot', required=True); p.add_argument('--output', required=True); p.add_argument('--site', default='https://volrota.ru')
    a = p.parse_args(argv); print(json.dumps(run(a.snapshot, a.output, a.site))); return 0


if __name__ == '__main__':
    try: sys.exit(main())
    except LoginDiagnosticError as exc:
        report_login_failure(exc)
    except Exception as exc:
        print(f'audit failed: {type(exc).__name__}', file=sys.stderr); sys.exit(1)
