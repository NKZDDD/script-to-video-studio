import base64
import hashlib
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from PIL import Image

from core import produce, uploader
from core.apiutil import ApiError
from core.providers import cangyuan as cy
from core.providers.base import ImageTask


def png(color):
    stream = io.BytesIO()
    Image.new('RGB', (32, 32), color).save(stream, format='PNG')
    raw = stream.getvalue()
    return raw, 'data:image/png;base64,' + base64.b64encode(raw).decode()


def fake_response(status):
    r = MagicMock()
    r.__enter__.return_value = r
    r.status_code = status
    return r


@pytest.mark.parametrize('failed', [False, True])
def test_uploads_same_bytes_with_signed_headers_and_submits_only_after_all_puts(monkeypatch, failed):
    p = cy.CangyuanProvider('dummy')
    images = [png('red'), png('blue')]
    sequence = []
    signed_headers = {'Content-Type': 'image/png', 'X-Signed-Test': 'required'}
    def request(method, path, **kw):
        if path == '/v1/images/uploads':
            i = sequence.count('sign')
            sequence.append('sign')
            raw = images[i][0]
            assert kw['submit'] is False
            assert kw['json_body'] == dict(bytes=len(raw), content_type='image/png',
                                           content_md5=base64.b64encode(hashlib.md5(raw).digest()).decode())
            return dict(upload_url=f'https://store.invalid/{i}', url=f'https://tmp.invalid/{i}', headers=signed_headers)
        sequence.append('generate')
        assert (method, path) == ('POST', '/v1/images/edits')
        assert kw['json_body']['images'] == ['https://tmp.invalid/0', 'https://tmp.invalid/1', 'https://tmp.invalid/0']
        return {'data': [{'url': 'https://result.invalid/a'}]}
    def put(url, **kw):
        i = sequence.count('put')
        sequence.append('put')
        assert url == f'https://store.invalid/{i}' and kw['data'] == images[i][0]
        assert kw['headers'] == signed_headers and not kw['allow_redirects']
        return fake_response(403 if i == 1 and failed else 200)
    monkeypatch.setattr(p.session, 'request', request)
    monkeypatch.setattr(p.session, 'save_item', Mock())
    monkeypatch.setattr(cy.requests, 'put', put)
    t = ImageTask('test', model=cy.NATIVE_UPLOAD_MODEL, size='1K', refs=[images[i][1] for i in (0, 1, 0)])
    if failed:
        with pytest.raises(ApiError, match='第 2 张.*尚未提交生成'):
            p.generate_image(t, 'out.png')
        assert sequence == ['sign','put','sign','put']
    else:
        p.generate_image(t, 'out.png')
        assert sequence == ['sign','put','sign','put','generate']


def test_native_resolver_bypasses_configured_r2_and_other_models_keep_it(tmp_path, monkeypatch):
    p = cy.CangyuanProvider()
    src = tmp_path/'ref.png'
    Image.effect_noise((96,96), 40).convert('RGB').save(src)
    monkeypatch.setattr(uploader, 'configured', lambda _: True)
    upload = Mock(return_value='https://r2.invalid/old')
    monkeypatch.setattr(uploader, 'to_url', upload)
    project = SimpleNamespace(root=str(tmp_path))
    for model in [cy.NATIVE_UPLOAD_MODEL, 'gpt-image-2.6']:
        resolve = produce.make_ref_resolver(project,p,{'upload':{'mode':'always'}},model,0)
        ref = resolve(str(src))
        if model == cy.NATIVE_UPLOAD_MODEL:
            assert ref.startswith('data:image/')
            upload.assert_not_called()
        else:
            assert ref == 'https://r2.invalid/old'
            upload.assert_called_once()


def test_url_inputs_are_downloaded_locally_and_corrupt_or_oversized_input_is_rejected(monkeypatch):
    raw, _ = png('green')
    response = fake_response(200)
    response.iter_content.return_value = [raw[:8], raw[8:]]
    get = Mock(return_value=response)
    monkeypatch.setattr(cy.requests, 'get', get)
    assert cy._reference_bytes('https://assets.invalid/image', None) == (raw, 'image/png')
    assert 'headers' not in get.call_args.kwargs
    with pytest.raises(ApiError):
        cy._reference_bytes('data:image/png;base64,@@@@', None)
    monkeypatch.setattr(cy, 'UPLOAD_MAX_BYTES', 10)
    with pytest.raises(ApiError, match='20 MB'):
        cy._reference_bytes('https://assets.invalid/image', None)
