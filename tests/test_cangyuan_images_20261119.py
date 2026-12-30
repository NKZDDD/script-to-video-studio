"""Contract regression from the public catalog fetched 2026-11-19; no paid requests."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.apiutil import ApiError
from core.model_catalog import model_kind
from core.providers.base import ImageTask
from core.providers.cangyuan import CangyuanProvider, IMAGE_MODELS, MODEL_PROFILES, TEXT_MODEL, model_options

DOCS = json.loads((Path(__file__).parent / 'fixtures/cangyuan_image_profiles_20261119.json').read_text(encoding='utf-8'))
MODELS = [m for m in DOCS if m != TEXT_MODEL]


def task(model, **kw):
    return ImageTask(kw.pop('prompt', 'A quiet lake'), model=model,
                     size=kw.pop('size', model_options(model)['default_size']), **kw)


def refs(n):
    return [f'https://reference.invalid/{i}.png' for i in range(n)]


def test_complete_key_catalog_coverage_and_legacy_names():
    assert len(MODELS) == 52
    assert set(MODEL_PROFILES) == set(MODELS) | {'gemini-nano-banana-3'}
    assert set(MODEL_PROFILES) <= set(IMAGE_MODELS)
    assert len(set(IMAGE_MODELS) - set(MODEL_PROFILES)) == 5
    cap = CangyuanProvider().capabilities()
    assert all(model_kind({'id': m}, cap) == ['image'] for m in MODELS)
    assert len([m for m in MODELS if m.startswith('gpt-image-2.6')]) == 10
    # A caller editing capabilities must not change the adapter's next request.
    cap['image']['model_options']['gpt-image-2.6']['max_refs'] = 0
    assert model_options('gpt-image-2.6')['max_refs'] == 9


@pytest.mark.parametrize('model', MODELS)
def test_every_model_accepts_default_request_only_declared_fields(model):
    p = CangyuanProvider()
    ref = refs(2) if model.endswith('-blend') else []
    path, body = p.build_image_body(task(model, refs=ref))
    fields = {v['name'] for v in DOCS[model]['params']}
    assert set(body) <= fields
    assert body['model'] == model
    assert body['async'] is True and body['n'] == 1
    assert path == ('/v1/images/edits' if ref else '/v1/images/generations')


@pytest.mark.parametrize('model', MODELS)
def test_per_model_reference_boundary_and_order(model):
    maximum = next((p['maxItems'] for p in DOCS[model]['params'] if p['name'] == 'images'), 0)
    assert model_options(model)['max_refs'] == maximum
    extra = {}
    if model.startswith('Midjourney-v8'):
        extra['reference_slots'] = [f'{k}_{i}' for k in ('image', 'sref') for i in range(1, 5)]
    provider = CangyuanProvider()
    _, body = provider.build_image_body(task(model, refs=refs(maximum), extra=extra))
    assert body.get('images', []) == refs(maximum)
    with pytest.raises(ApiError):
        provider.build_image_body(task(model, refs=refs(maximum+1), extra=extra))


@pytest.mark.parametrize('model,resolution,field,expected', [
    ('gpt-image-2.6-x', '2K', 'tier', '2k'),
    ('doubao-seedream-5-0-lite-x', '3K', 'resolution', '3K'),
    ('doubao-seedream-5-0-pro', '2K', 'quality', '2k'),
    ('doubao-seedream-5-0-pro-x', '2K', 'resolution', '2K'),
    ('doubao-seedream-5-5', '2K', 'resolution', '2k'),
    ('doubao-seedream-5-5-x', '1.5K', 'resolution', '1.5K'),
    ('flux-3-image', '768SQ', 'resolution', '768sq'),
    ('flux-3-image', '1.5K', 'resolution', '1.5K'),
    ('flux-3-klein', '4K', 'resolution', '4K'),
    ('gemini-nano-banana-2.1', '4K', 'quality', '4k'),
    ('gemini-nano-banana-3', '4K', 'quality', '4k'),
])
def test_resolution_maps_to_exact_provider_field(model, resolution, field, expected):
    _, body = CangyuanProvider().build_image_body(task(model, extra={'resolution': resolution}))
    assert body[field] == expected
    assert set(body) & {'quality', 'tier', 'resolution'} == {field}


@pytest.mark.parametrize('count', [0, 14])
def test_banana3_8k_matches_public_options_and_create_payload(count):
    model = 'gemini-nano-banana-3'
    p = CangyuanProvider()
    opts = p.capabilities()['image']['model_options']
    assert opts[model]['resolutions'] == ['1K', '2K', '4K', '8K']
    assert MODEL_PROFILES[model]['params']['quality']['enum'] == ['1k', '2k', '4k', '8k']
    assert opts['gemini-nano-banana-2.1']['resolutions'] == ['1K', '2K', '4K']
    path, body = p.build_image_body(task(model, size='9:16', refs=refs(count), extra={'resolution': '8K'}))
    assert path == ('/v1/images/edits' if count else '/v1/images/generations')
    assert (body['model'], body['size'], body['quality']) == (model, '9:16', '8k')
    assert body.get('images', []) == refs(count)
    assert 'resolution' not in body
    with pytest.raises(ApiError):
        p.build_image_body(task('gemini-nano-banana-2.1', extra={'resolution': '8K'}))


def test_x_series_fixed_tier_and_conflicting_inputs():
    p = CangyuanProvider()
    _, body = p.build_image_body(task('gpt-image-2.6-x', extra={'series': 'sunburst', 'resolution': '4K'}))
    assert (body['model'], body['series'], body['tier']) == ('gpt-image-2.6-x', 'sunburst', '4k')
    _, fixed = p.build_image_body(task('gpt-image-2.6-flare-4k', extra={'resolution': '4K'}))
    assert not {'series', 'tier', 'resolution', 'quality'} & set(fixed)
    for extra in [{'series': 'other'}, {'tier': '1k', 'resolution': '2K'}]:
        with pytest.raises(ApiError):
            p.build_image_body(task('gpt-image-2.6-x', extra=extra))


@pytest.mark.parametrize('model,size', [
    ('gpt-image-2.6-flare-4k', '4096x4096'),
    ('gpt-image-2.6-flare-1k', '2048x2048'),
    ('gpt-image-2.6-flare-2k', '1001x1001'),
    ('gpt-image-2.6-flare-2k', '2000x400'),
    ('doubao-seedream-5-5-261028', '9:16'),
    ('doubao-seedream-5-5-261028', '512x512'),
    ('doubao-seedream-5-5-x', '1024x1024'),
    ('doubao-seedream-5-5', '1024x1024'),
    ('doubao-seedream-5-0-lite-x', '1024x1024'),
    ('doubao-seedream-5-0-pro-x', '1024x1024'),
    ('flux-3-image', '1024x1024'),
    ('mu1-muse-image', '1024x1024'),
])
def test_explicitly_invalid_size_is_stopped_before_submission(model, size):
    with pytest.raises(ApiError):
        CangyuanProvider().build_image_body(task(model, size=size))


def test_pixels_and_native_size_are_sent_without_recalculation():
    p = CangyuanProvider()
    for model, size in [('gpt-image-2.6-flare-4k', '3840x2160'),
                        ('doubao-seedream-5-5-261028', '1536x1024'),
                        ('doubao-seedream-5-5-261028', '1.5K'),
                        ('mu1-muse-image', '16:9')]:
        assert p.build_image_body(task(model, size=size))[1]['size'] == size


def test_mj_requires_intentional_reference_roles_over_four():
    p = CangyuanProvider()
    with pytest.raises(ApiError, match='reference_slots'):
        p.build_image_body(task('Midjourney-v8.1', refs=refs(5)))
    roles = ['image_1', 'image_2', 'image_3', 'image_4', 'sref_1']
    body = p.build_image_body(task('Midjourney-v8.1', refs=refs(5), extra={'reference_slots': roles, 'hd': False, 'iw': 1.2}))[1]
    assert body['reference_slots'] == roles and body['hd'] is False
    for extra in [{'reference_slots': ['image_1']*5}, {'sw': 15}, {'iw': 1.25}]:
        with pytest.raises(ApiError):
            p.build_image_body(task('Midjourney-v8.2', refs=refs(5), extra=extra))


def test_blend_uses_two_images_and_empty_prompt_describe_excluded():
    p = CangyuanProvider()
    assert p.build_image_body(task('mj2-midjourney-blend', refs=refs(2)))[1]['prompt'] == ''
    for count in (0, 1, 3):
        with pytest.raises(ApiError):
            p.build_image_body(task('mj2-midjourney-blend', refs=refs(count)))
    assert p.filter_catalog([{'id': m} for m in DOCS]) == [{'id': m} for m in MODELS]
    assert TEXT_MODEL not in p.capabilities()['image']['models']
    with pytest.raises(ApiError, match='文字'):
        p.build_image_body(ImageTask('', model=TEXT_MODEL, refs=refs(1)))


def test_optional_fields_are_validated_and_internal_fields_not_leaked():
    p = CangyuanProvider()
    body = p.build_image_body(task('flux-3-klein', extra={'enable_prompt_expansion': False, 'seed': '42',
                                'output_format': 'webp', 'local_task_id': 'private', 'series': 'irrelevant'}))[1]
    assert body['enable_prompt_expansion'] is False and body['seed'] == '42'
    assert 'local_task_id' not in body and 'series' not in body
    for extra in [{'output_format': 'bmp'}, {'enable_prompt_expansion': 'false'}]:
        with pytest.raises(ApiError):
            p.build_image_body(task('flux-3-klein', extra=extra))


def test_transparency_layers_and_gif_cannot_silently_lose_output():
    p = CangyuanProvider()
    p.session.request = Mock()
    body = p.build_image_body(task('doubao-seedream-5-5-x', extra={'background': 'transparent'}))[1]
    assert body['output_format'] == 'png'
    with pytest.raises(ApiError):
        p.generate_image(task('doubao-seedream-5-5-261028', refs=refs(1),
                              extra={'layer_decomposition': True}), 'out.png')
    with pytest.raises(ApiError):
        p.generate_image(task('gpt-image-2.6', extra={'output_format': 'gif'}), 'out.png')
    p.session.request.assert_not_called()


@pytest.mark.parametrize('model', MODELS)
def test_new_models_submit_and_retrieve_without_changing_model_or_endpoint(model, tmp_path):
    p = CangyuanProvider()
    p.session.request = Mock(return_value={'id': 'created-id', 'status': 'queued'})
    p.session.poll = Mock(return_value=['https://output.invalid/image.png'])
    p.session.save_item = Mock()
    if model == 'doubao-seedream-5-5-261028':
        p._upload_reference = Mock(return_value='https://tmp.invalid/image.png')
    reference = refs(2) if model.endswith('-blend') else refs(1) if model_options(model)['max_refs'] else []
    result = p.generate_image(task(model, refs=reference), str(tmp_path/'output.png'), log=lambda _: None)
    path = '/v1/images/edits' if reference else '/v1/images/generations'
    assert p.session.request.call_args.args == ('POST', path)
    assert p.session.request.call_args.kwargs['json_body']['model'] == model
    assert p.session.poll.call_args.args == (path+'/{id}', 'created-id')
    assert result['task_id'] == 'created-id' and result['model'] == model
    assert p.session.request.call_count == 1


def test_seedream_pro_old_invalid_resolution_is_not_silently_ignored():
    with pytest.raises(ApiError):
        CangyuanProvider().build_image_body(task('doubao-seedream-5-0-pro', extra={'resolution': '4K'}))
