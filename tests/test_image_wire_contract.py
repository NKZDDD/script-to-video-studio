import base64
from email.parser import BytesParser
from email.policy import default
import json
import io
from pathlib import Path

import pytest
import requests
from PIL import Image

from core.apiutil import ApiError
from core.providers.base import ImageTask
from core.providers.cangyuan import CangyuanProvider, model_options
from core.providers.valeclouds import ValeCloudsProvider


def test_ny_multipart_has_form_model_prompt_and_image_file(monkeypatch):
    image = io.BytesIO(); Image.new('RGB', (16, 16), 'blue').save(image, format='PNG')
    payload = image.getvalue()
    provider = ValeCloudsProvider('FAKE', 'https://upstream.invalid')
    monkeypatch.setattr(provider.session, 'save_item', lambda *a, **kw: None)
    calls = []
    def send(adapter, request, **kwargs):
        calls.append(request)
        message = BytesParser(policy=default).parsebytes(
            ('Content-Type: ' + request.headers['Content-Type'] + '\r\n\r\n').encode() + request.body)
        parts = list(message.iter_parts())
        fields = {p.get_param('name', header='content-disposition'): p.get_payload(decode=True).decode()
                  for p in parts if p.get_filename() is None}
        assert fields == dict(model='gpt-image-2.5-sunburst', prompt='产品图', n='1', size='1024x1024')
        images = [p for p in parts if p.get_filename() is not None]
        assert len(images) == 1 and images[0].get_payload(decode=True) == payload
        response = requests.Response(); response.status_code = 200
        response._content = json.dumps({'data': [{'url': 'https://result.invalid/out.png'}]}).encode()
        response.request = request; response.url = request.url
        return response
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    provider.generate_image(ImageTask('产品图', model='gpt-image-2.5-sunburst', size='1024x1024',
        refs=['data:image/png;base64,' + base64.b64encode(payload).decode()]), 'unused.png')
    assert len(calls) == 1


def test_cangyuan_z_image_turbo_is_text_only_and_preserves_model():
    provider = CangyuanProvider()
    assert model_options('Z-Image-Turbo')['max_refs'] == 0
    for size in ('1:1', '4:3', '3:4', '16:9', '9:16', 'square_hd', 'portrait_16_9'):
        task = ImageTask('产品图', model='Z-Image-Turbo', size=size)
        path, body = provider.build_image_body(task)
        assert path == '/v1/images/generations'
        assert body == {'model': 'Z-Image-Turbo', 'prompt': '产品图', 'size': size,
                        'n': 1, 'response_format': 'url', 'async': True}
        task.refs = ['https://reference.invalid/image.png']
        with pytest.raises(ApiError, match='最多接收 0 张参考图'):
            provider.build_image_body(task)
    task = ImageTask('产品图', model='Z-Image-Turbo', size='8:1')
    with pytest.raises(ApiError, match='不支持 size'):
        provider.build_image_body(task)
    root = Path(__file__).resolve().parents[1]
    assert (root / 'provider_patches/zz_cangyuan.py').read_bytes() == (root / 'core/providers/cangyuan.py').read_bytes()
