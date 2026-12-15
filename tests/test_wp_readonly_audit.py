import json

import pytest

from scripts.wp_readonly_audit import (LoginDiagnosticError, NetworkGuard, classify, load_snapshot,
    login_diagnostics, login_failed, report_login_failure, stable_inventory, snapshot_manifest, _write_private)


class Request:
    def __init__(self, method, url): self.method, self.url = method, url
class Route:
    def __init__(self, method, url): self.request=Request(method,url); self.action=None
    def continue_(self): self.action='continue'
    def abort(self): self.action='abort'


class Locator:
    def __init__(self, count, text=''): self.value=count; self.text=text
    def count(self): return self.value
    def inner_text(self): return self.text
class DiagnosticPage:
    url='https://volrota.ru/wp-login.php?error=secret-value'
    def locator(self, selector):
        if selector=='#login_error': return Locator(0)
        return Locator({'#user_login':1,'input[name*="captcha" i], iframe[src*="captcha" i]':0,
                        'input[autocomplete="one-time-code"], input[name*="otp" i], input[name*="2fa" i]':0,
                        '#login_error':0}[selector])


def test_network_guard_allows_only_get_head_and_single_login_post():
    g=NetworkGuard('https://volrota.ru')
    for url in ('https://volrota.ru/wp-login.php','https://volrota.ru/wp-admin/','https://volrota.ru/wp-admin/admin-ajax.php?action=rest-nonce',
                'https://volrota.ru/wp-json/wp/v2/users/me?context=edit',
                *[f'https://volrota.ru/wp-json/wp/v2/posts?context=edit&status={s}&page=1' for s in ('draft','publish','pending','future','private','trash')]):
        r=Route('GET',url); g(r); assert r.action=='continue'
    r=Route('POST','https://volrota.ru/wp-login.php'); g(r); assert r.action=='continue'
    for method,url in [('POST','https://volrota.ru/wp-login.php'),('POST','https://volrota.ru/wp-json/wp/v2/posts'),
                       ('DELETE','https://volrota.ru/x'),('GET','https://evil.test/'),
                       ('GET','https://volrota.ru/wp-admin/post.php?action=delete&post=1'),
                       ('GET','https://volrota.ru/wp-json/wp/v2/posts/1?context=edit'),
                       ('GET','https://volrota.ru/wp-json/wp/v2/posts/1?context=edit'),
                       ('GET','https://volrota.ru/wp-json/wp/v2/posts?context=edit&status=draft&foo=delete')]:
        r=Route(method,url); g(r); assert r.action=='abort'


def test_snapshot_is_anchor_limited_and_validates_keys(tmp_path):
    p=tmp_path/'s.json'
    p.write_text(json.dumps({'complete':True,'target_id':'-1_2','target_date':123,'posts':[
        {'id':'-1_3','text':'new'}, {'id':'-1_2','text':'anchor'}, {'id':'-1_1','text':'older'}, {'id':'bad'}]}))
    rows,date=load_snapshot(p)
    assert [r['id'] for r in rows]==['-1_3','-1_2'] and date==123
    p.write_text(json.dumps({'complete':False,'posts':[]}))
    with pytest.raises(ValueError): load_snapshot(p)


def test_legacy_ambiguity_is_not_reported_absent():
    posts=[{'id':'-1_5','text':'Distinctive exact legacy headline'}]
    remote=[{'id':7,'status':'publish','title':{'raw':'Distinctive exact legacy headline'},'content':{'raw':'unrelated'}}]
    result=classify(posts,remote)
    assert result['uncertain']==[{'vk_id':'-1_5'}] and result['unmatched']==[]


def test_real_snapshot_id_shape_filters_before_anchor_by_timestamp_not_order(tmp_path):
    p=tmp_path/'surface.json'
    p.write_text(json.dumps({'complete':True,'target_id':'-158520732_22540','target_date':1000,'posts':[
        {'id':'vk:-158520732_22540','date':1000,'text':'anchor'},
        {'id':'vk:-158520732_22541','date':1200,'text':'newer'},
        {'id':'vk:-158520732_22539','date':999,'text':'older same scan window'},
        {'id':'vk:-158520732_22538','date':998,'text':'pinned older','is_pinned':True}] }))
    rows,date=load_snapshot(p)
    assert date==1000
    assert {row['id'] for row in rows}=={'-158520732_22540','-158520732_22541'}


def test_exact_source_identity_does_not_match_numeric_prefix():
    source=[{'id':'-158520732_22540','text':'source text'}]
    wrong=[{'id':2,'status':'publish','title':{'raw':'other'},'content':{'raw':'<!-- volrota-vk-source: -158520732_225400 -->'}}]
    assert classify(source,wrong)['unmatched']==[{'vk_id':'-158520732_22540'}]
    right=[{'id':3,'status':'publish','title':{'raw':'other'},'content':{'raw':'<!-- volrota-vk-source: -158520732_22540 -->'}}]
    assert classify(source,right)['published']==[{'vk_id':'-158520732_22540','wp_id':3,'status':'publish','evidence':'vk_identity'}]


def test_nonpublished_wp_status_is_reported_separately():
    source=[{'id':'-158520732_22540','text':'source text'}]
    for status in ('pending','future','private','trash'):
        row={'id':8,'status':status,'title':{'raw':'other'},
             'content':{'raw':'<!-- volrota-vk-source: -158520732_22540 -->'}}
        result=classify(source,[row])
        assert result['other_status']==[{'vk_id':'-158520732_22540','wp_id':8,'status':status,'evidence':'vk_identity'}]
        assert result['unmatched']==[]


def test_vk_ru_link_matches_full_identity_only():
    source=[{'id':'-158520732_22540','text':'source text'}]
    exact={'id':9,'status':'publish','title':{'raw':'other'},
           'content':{'raw':'https://www.vk.ru/wall-158520732_22540'}}
    assert classify(source,[exact])['published']==[{'vk_id':'-158520732_22540','wp_id':9,'status':'publish','evidence':'vk_identity'}]
    longer={'id':10,'status':'publish','title':{'raw':'other'},
            'content':{'raw':'https://vk.ru/wall-158520732_225400'}}
    assert classify(source,[longer])['unmatched']==[{'vk_id':'-158520732_22540'}]


@pytest.mark.parametrize('suffix', ['garbage','0','_extra'])
def test_vk_link_rejects_non_url_id_suffixes(suffix):
    source=[{'id':'-158520732_22540','text':'source text'}]
    row={'id':11,'status':'publish','title':{'raw':'other'},
         'content':{'raw':f'https://vk.ru/wall-158520732_22540{suffix}'}}
    assert classify(source,[row])['unmatched']==[{'vk_id':'-158520732_22540'}]


@pytest.mark.parametrize('suffix', ['', '?w=wall-1_2', '#comments', '"', "'", '>', ' '])
def test_vk_link_accepts_url_end_query_and_fragment(suffix):
    source=[{'id':'-158520732_22540','text':'source text'}]
    row={'id':12,'status':'publish','title':{'raw':'other'},
         'content':{'raw':f'https://vk.ru/wall-158520732_22540{suffix}'}}
    assert classify(source,[row])['published']==[{'vk_id':'-158520732_22540','wp_id':12,'status':'publish','evidence':'vk_identity'}]


def test_vk_link_in_html_href_and_plain_text_is_recognized():
    source=[{'id':'-158520732_22540','text':'source text'}]
    for content in ('<a href="https://vk.ru/wall-158520732_22540">link</a>',
                    'Источник: https://vk.ru/wall-158520732_22540'):
        row={'id':13,'status':'publish','title':{'raw':'other'},'content':{'raw':content}}
    assert classify(source,[row])['published']==[{'vk_id':'-158520732_22540','wp_id':13,'status':'publish','evidence':'vk_identity'}]


def test_full_exact_legacy_title_and_text_is_confirmed_with_evidence():
    body='Полный текст сообщения с достаточной длиной для точного сопоставления. ' * 3
    source=[{'id':'-158520732_22540','text':body}]
    row={'id':14,'status':'publish','title':{'raw':body[:200]},'content':{'raw':f'<p>{body}</p>'}}
    assert classify(source,[row])['published']==[{'vk_id':'-158520732_22540','wp_id':14,'status':'publish',
                                                   'evidence':'exact_normalized_title_and_full_text'}]


def test_no_marker_or_text_evidence_is_unmatched_not_absent():
    source=[{'id':'-158520732_22540','text':'A unique source post'}]
    row={'id':15,'status':'publish','title':{'raw':'Completely unrelated'},'content':{'raw':'No relation.'}}
    result=classify(source,[row])
    assert result['unmatched']==[{'vk_id':'-158520732_22540'}]
    assert 'absent' not in result


def test_same_legacy_identity_cannot_be_assigned_to_two_source_posts():
    body='Одинаковый полный текст уведомления для проверки коллизии legacy identity.' * 2
    sources=[{'id':'-158520732_22540','text':body},{'id':'-158520732_22541','text':body}]
    wp=[{'id':17,'status':'publish','title':{'raw':body},'content':{'raw':f'<p>{body}</p>'}}]
    result=classify(sources,wp)
    assert result['uncertain']==[{'vk_id':'-158520732_22540'},{'vk_id':'-158520732_22541'}]
    assert result['published']==[]


def test_short_exact_legacy_text_remains_uncertain():
    body='Одинаковое короткое объявление.'
    sources=[{'id':'-158520732_22540','text':body}]
    wp=[{'id':18,'status':'publish','title':{'raw':body},'content':{'raw':f'<p>{body}</p>'}}]
    result=classify(sources,wp)
    assert result['uncertain']==[{'vk_id':'-158520732_22540'}]
    assert result['published']==[]


def test_stable_inventory_reads_every_status_twice_and_detects_changes():
    class Adapter:
        def __init__(self, changing=False): self.calls=[]; self.changing=changing
        def _collection(self, resource, nonce, status, **kwargs):
            self.calls.append(status)
            version=1 if not self.changing or len(self.calls) <= 6 else 2
            return [{'id':1,'status':status,'title':{'raw':f't{version}'},'content':{'raw':'body'}}]
    adapter=Adapter()
    rows=stable_inventory(adapter,'n')
    assert len(rows)==6 and adapter.calls==['draft','publish','pending','future','private','trash']*2
    with pytest.raises(RuntimeError,match='changed'):
        stable_inventory(Adapter(changing=True),'n')


def test_snapshot_manifest_hashes_raw_bytes_and_has_expected_fields(tmp_path):
    p=tmp_path/'snapshot.json'
    raw=b'{"complete":true,"target_id":"vk:-1_2"}'
    p.write_bytes(raw)
    manifest=snapshot_manifest(p,[{'id':'-1_2'}],123)
    import hashlib
    assert manifest=={'snapshot_sha256':hashlib.sha256(raw).hexdigest(),'target_id':'-1_2',
                      'target_date':123,'snapshot_count':1,'complete':True}


def test_private_writer_rejects_repo_path_and_chmods_existing_file(tmp_path):
    import os
    existing=tmp_path/'report.json'
    existing.write_text('old')
    _write_private(existing,{'ok':True})
    if os.name=='posix': assert existing.stat().st_mode & 0o777==0o600
    repo_output=__import__('pathlib').Path(__file__).resolve().parents[1]/'unsafe-report.json'
    with pytest.raises(ValueError,match='outside repository'):
        _write_private(repo_output,{'ok':True})


def test_guard_rejects_untrusted_origins():
    for origin in ('https://evil.example','http://volrota.ru','https://volrota.ru:444'):
        with pytest.raises(ValueError): NetworkGuard(origin)


def test_login_diagnostics_are_redacted_and_login_form_means_failure():
    g=NetworkGuard('https://volrota.ru')
    details=login_diagnostics(DiagnosticPage(),g)
    assert details['path']=='/wp-login.php' and details['login_form'] and not details['login_error']
    assert details['blocked_routes']==0 and details['login_posts']==0 and details['login_open']
    assert 'secret-value' not in str(details)
    assert login_failed(details)


def test_network_guard_counts_blocked_routes():
    g=NetworkGuard('https://volrota.ru')
    r=Route('GET','https://volrota.ru/wp-admin/post.php?action=delete')
    g(r)
    assert r.action=='abort' and g.blocked==1


def test_login_diagnostic_error_contains_only_safe_fields():
    safe={'path':'/wp-login.php','login_form':True,'captcha':False,'mfa':False,'login_error':False,
          'login_error_flags':{'invalid_password':False,'unknown_login':False,'cookies_blocked':False,'captcha_or_limit':False,'two_factor':False,'other':False},
          'blocked_routes':4,'login_open':False,'login_posts':1}
    err=LoginDiagnosticError({**safe,'query':'secret','html':'secret'})
    assert err.diagnostics==safe
    assert 'secret' not in str(err)


def test_login_failure_exit_code_and_no_secret_output(capsys):
    with pytest.raises(SystemExit) as ex:
        report_login_failure(LoginDiagnosticError({'path':'/wp-login.php','login_form':True,'captcha':False,'mfa':False,
            'login_error':True,'login_error_flags':{'invalid_password':True},'blocked_routes':4,'login_open':False,'login_posts':1,'password':'secret'}))
    assert ex.value.code==1
    out=capsys.readouterr().err
    assert 'invalid_password' in out and 'secret' not in out


def test_login_error_text_is_reduced_to_boolean_categories():
    class ErrorPage(DiagnosticPage):
        def locator(self, selector):
            if selector=='#login_error': return Locator(1,'Неверный пароль для user@example.test password=secret')
            return super().locator(selector)
    g=NetworkGuard('https://volrota.ru')
    details=login_diagnostics(ErrorPage(),g)
    assert details['login_error_flags']['invalid_password'] is True
    assert details['login_error_flags']['other'] is False
    assert 'secret' not in str(details) and 'user@example.test' not in str(details)
