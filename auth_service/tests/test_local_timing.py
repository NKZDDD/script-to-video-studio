import pytest

from test_diagnostics import env, event, account, login, PASSWORD, DEVICE
from studio_auth.local_timing import Timing


def test_timings_survive_authenticated_upload_storage_and_export(env):
    c, auth, _ = env
    token = auth.login('customer', PASSWORD, DEVICE, 'test', 'test')['access_token']
    data = event(timing={'stages_ms': {'materials': 1200, 'outputs_scan': 400},
                        'counts': {'files_read': 2, 'cache_hits': 30}})
    result = c.post('/api/v1/auth/diagnostics', headers={'Authorization': 'Bearer '+token},
                    json={'device_id': DEVICE, 'events': [data]})
    assert result.status_code == 200
    login(c)
    exported = account(c, source='client').json()['events'][0]
    assert exported['timing'] == data['timing']


@pytest.mark.parametrize('value', [
    {'stages_ms': {'C:/secret/config.json': 1}}, {'counts': {'api_key': 5}},
    {'counts': {'files_read': 'secret'}}, {'stages_ms': {'materials': -1}},
    {'stages_ms': {'materials': True}}, {'stages_ms': {'materials': 604800001}},
])
def test_timing_rejects_unbounded_or_private_values(value):
    with pytest.raises(ValueError):
        Timing.model_validate(value)


def test_admin_timing_display_uses_labels_and_escapes_unknown_fields():
    from pathlib import Path
    import subprocess
    import shutil
    if not shutil.which('node'):
        pytest.skip('Node.js required')
    web = Path(__file__).resolve().parents[1]/'studio_auth/web'
    source = (web/'diagnostics.js').read_text(encoding='utf-8')
    setup = r'''
const assert=require('node:assert/strict');
const element={innerHTML:'',querySelector(){return {};}};
global.document={createElement(){return element;},body:{append(){}},querySelector(){return {addEventListener(){}};}};
global.esc=v=>String(v??'').replaceAll('<','&lt;').replaceAll('>','&gt;');
'''
    checks = r'''
const html=studioLocalTiming({timing:{stages_ms:{materials:1200,outputs_scan:300},counts:{files_read:2,cache_hits:50}}});
assert(html.includes('材料与版本')&&html.includes('1.200 秒')&&html.includes('文件缓存命中')&&html.includes('50'));
assert(studioLocalTiming({})==='');
assert(!studioLocalTiming({timing:{counts:{'<script>':'<img>'}}}).includes('<script>'));
'''
    result = subprocess.run(['node', '-'], input=setup+source+checks, text=True, encoding='utf-8', capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
