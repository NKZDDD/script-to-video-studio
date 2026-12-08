from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from studio_auth import billing
from studio_auth.billing_media import mp4_duration_ms
from studio_auth.service import AuthError
from test_admin import PASSWORD, env, login, post
from test_provisioning import DEVICE, client_token, event, verify
from test_team import assign

__all__ = ['env']  # Make the shared account fixture available in this test module.


def statement(c, name):
    r = c.get('/admin/api/billing/accounts/' + name, params={'period': 'all'})
    assert r.is_success, r.text
    return r.json()


def balance(c, name, amount):
    w = statement(c, name)['wallet']
    return post(
        c,
        'billing/accounts/' + name + '/balance',
        {'amount': amount, 'expected': w['balance'] if w['enabled'] else None, 'owner': w['owner']},
    )


def price(c, rate, customer='', expected=None, kind='video'):
    return post(
        c,
        'billing/prices',
        {
            'customer': customer,
            'rate': rate,
            'expected': expected,
            'provider': 'julun',
            'model': 'test-model',
            'kind': kind,
        },
    )


def test_employee_wallet_price_snapshot_and_retrieval(env):
    c, a, _ = env
    for name in ('parent', 'other'):
        a.create_user(name, PASSWORD)
    login(c)
    assert assign(c, 'customer', 'parent').is_success
    assert balance(c, 'parent', 1000000).is_success
    assert price(c, 20000).is_success and price(c, 12500, 'parent').is_success
    assert price(c, 9000, 'customer').is_success
    login(c, 'parent')
    assert balance(c, 'customer', 400000).is_success
    assert balance(c, 'parent', 2000000).status_code == 404
    assert price(c, 0, 'customer', 9000).status_code == 403
    assert c.get('/admin/api/billing/accounts/other').status_code == 404
    h = client_token(c)
    assert verify(c, h).status_code == 426
    assert verify(c, {**h, 'X-Respect-Quota': '1'}).is_success
    assert verify(c, {**h, 'X-Respect-Quota': '1', 'X-Respect-Billing': '1'}).is_success
    e = event()
    body = {'device_id': DEVICE, 'event_id': e['event_id']}
    assert c.post('/api/v1/auth/quota/reserve', json=body, headers=h).status_code == 426
    item = {'provider': e['provider'], 'model': e['model'], 'kind': 'video', 'units': 10}

    def reserve(data):
        return c.post('/api/v1/auth/quota/reserve', json=dict(body, item=data), headers=h)

    def report(status, seq, ms=None):
        return c.post(
            '/api/v1/auth/usage',
            headers=h,
            json={'device_id': DEVICE, 'events': [dict(e, status=status, sequence=seq, output_ms=ms)]},
        )

    assert reserve(item).is_success and reserve(item).is_success
    assert reserve(dict(item, units=11)).status_code == 409
    assert statement(c, 'customer')['wallet']['free'] == 310000
    assert report('unknown', 2).is_success
    assert statement(c, 'parent')['wallet']['held'] == 90000
    login(c)
    assert price(c, 15000, 'customer', 9000).is_success
    assert report('completed', 3, 8500).is_success and report('completed', 3, 8500).is_success
    login(c, 'parent')
    d = statement(c, 'parent')
    assert d['wallet']['balance'] == 923500 and d['wallet']['free'] == 600000
    assert len(d['items']) == 1 and d['items'][0]['rate'] == 9000
    assert d['models'][0]['cost'] == 76500 and d['models'][0]['video_ms'] == 8500
    assert d['employees'][0]['username'] == 'customer'
    assert statement(c, 'customer')['wallet']['free'] == 323500
    assert reserve(item).status_code == 409
    login(c, 'customer')
    assert c.get('/admin/api/billing/accounts/parent').status_code == 404
    assert balance(c, 'customer', 99999).status_code == 404


def test_concurrent_budget_and_failed_hold_after_reassignment(env):
    c, a, clock = env
    a.create_user('owner', PASSWORD)
    login(c)
    assert assign(c, 'customer', 'owner').is_success
    assert balance(c, 'owner', 10000).is_success and balance(c, 'customer', 10000).is_success
    assert price(c, 10000, kind='image').is_success
    uid = statement(c, 'customer')['wallet']['owner']
    with a.store.connect() as db:
        child = db.execute("SELECT id FROM users WHERE username='customer'").fetchone()[0]
    barrier = Barrier(2)

    def reserve(app):
        barrier.wait()
        try:
            with a.store.connect(write=True) as db:
                billing.reserve(db, child, app, str(uuid4()), clock[0], ('julun', 'test-model', 'image', 1))
        except AuthError as exc:
            assert exc.code == 'money_exhausted'
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(reserve, ['studio', 'batch'])) == [False, True]
    assert balance(c, 'owner', 0).status_code == 409
    assert assign(c, 'customer', '', 'owner').is_success
    with a.store.connect(write=True) as db:
        row = db.execute('SELECT * FROM money_attempts WHERE user_id=?', (child,)).fetchone()
        billing.settle(db, row, 'failed')
        assert billing.wallet(db, uid)['free'] == 10000
        assert not billing.wallet(db, child)['enabled']


def test_missing_price_duration_correction_and_free_model(env):
    c, _, _ = env
    login(c)
    assert balance(c, 'customer', 100000).is_success
    h = client_token(c)
    e = event()
    item = {'provider': e['provider'], 'model': e['model'], 'kind': 'video', 'units': 4}

    def reserve():
        return c.post(
            '/api/v1/auth/quota/reserve',
            headers=h,
            json={'device_id': DEVICE, 'event_id': e['event_id'], 'item': item},
        )

    assert reserve().status_code == 409
    assert price(c, 10000).is_success and reserve().is_success
    path = 'billing/accounts/customer/duration/' + e['event_id']
    assert post(c, path, {'output_ms': 3500}).status_code == 409
    assert c.post(
        '/api/v1/auth/usage', headers=h, json={'device_id': DEVICE, 'events': [dict(e, status='completed')]}
    ).is_success
    pending = statement(c, 'customer')
    assert pending['wallet']['held'] == 40000 and pending['items'][0]['needs_duration']
    assert post(c, path, {'output_ms': 5500}).is_success
    d = statement(c, 'customer')
    assert d['models'][0]['video_ms'] == 5500 and d['wallet']['free'] == 60000
    assert post(c, path, {'output_ms': 5500}).status_code == 409
    assert price(c, 0, expected=10000).is_success
    e = event()
    assert reserve().is_success


def test_mp4_clock_reads_duration_including_extended_boxes(tmp_path):
    def box(kind, data):
        return (len(data) + 8).to_bytes(4, 'big') + kind + data

    for version, width in [(0, 4), (1, 8)]:
        mvhd = (
            bytes([version])
            + bytes(3 + width * 2)
            + (1000).to_bytes(4, 'big')
            + (14500).to_bytes(width, 'big')
        )
        movie = box(b'mvhd', mvhd)
        path = tmp_path / 'clip.mp4'
        path.write_bytes(
            box(b'mdat', b'x' * 50) + b'\0\0\0\1moov' + (16 + len(movie)).to_bytes(8, 'big') + movie
        )
        assert mp4_duration_ms(path) == 14500
        path.write_bytes(path.read_bytes()[:-1])
        assert mp4_duration_ms(path) is None


def test_account_portal_price_and_allocation(env):
    pw = pytest.importorskip('playwright.sync_api')
    from test_admin import ORIGIN

    client, auth, _ = env
    auth.create_user('parent', PASSWORD)
    login(client)
    assert assign(client, 'customer', 'parent').is_success
    assert balance(client, 'parent', 1000000).is_success

    def serve(route):
        req = route.request
        headers = {'Origin': ORIGIN, 'X-CSRF-Token': req.headers.get('x-csrf-token', '')}
        if req.post_data:
            headers['content-type'] = 'application/json'
        response = client.request(req.method, req.url, headers=headers, content=req.post_data)
        route.fulfill(
            status=response.status_code,
            content_type=response.headers.get('content-type'),
            body=response.content,
        )

    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('dialog', lambda d: d.accept())
        page.route(ORIGIN + '/**', serve)
        page.goto(ORIGIN + '/admin/')
        page.get_by_role('button', name='模型定价').click()
        form = page.locator('#price-form')
        form.locator('[name=provider]').fill('julun')
        form.locator('[name=model]').fill('test-model')
        form.locator('[name=rate]').fill('1.25')
        form.get_by_role('button', name='保存默认价格').click()
        pw.expect(page.locator('#billing-content table')).to_contain_text('¥1.25')
        login(client, 'parent')
        page.reload()
        page.locator('[data-billing-user=customer]').click()
        page.locator('#wallet-edit input').fill('35')
        page.get_by_role('button', name='保存余额').click()
        pw.expect(page.locator('#billing-content strong')).to_contain_text('¥35.00')
        pw.expect(page.locator('#money-special')).to_have_count(0)
        assert statement(client, 'parent')['wallet']['free'] == 650000
        assert not errors
        browser.close()
