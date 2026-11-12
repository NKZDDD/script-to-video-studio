"""Exercise the real dialog events under delayed/failed shared-drive responses."""
import re
from pathlib import Path

import pytest


@pytest.fixture
def page():
    pw = pytest.importorskip('playwright.sync_api')
    root = Path(__file__).resolve().parents[1]
    startup = 'safe(async()=>{await window.StudioLogin.ready;await reloadBoot();render();tick();await refreshCloudConfiguration();})();'
    source = (root / 'web/agent.js').read_text(encoding='utf-8')
    assert startup in source
    source = source.replace(startup, 'window.testUI={S,outputs,actions,dialog};')
    html = re.sub(r'<script.*?</script>', '', (root / 'web/agent.html').read_text(encoding='utf-8'))
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(channel='msedge', headless=True)
        page = browser.new_page(viewport={'width': 1280, 'height': 900})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.route('**/*', lambda r: r.fulfill(body=html, content_type='text/html')
                   if r.request.url == 'http://studio.test/' else r.abort())
        page.goto('http://studio.test/')
        page.add_style_tag(content=(root / 'web/agent.css').read_text(encoding='utf-8'))
        page.evaluate('''() => {
          window.calls=[];
          window.fetch=(url,options={})=>{
            if(url.includes('/files?'))return Promise.resolve({ok:true,json:async()=>({items:[]})});
            return new Promise((resolve,reject)=>{
              const call={url,body:options.body?JSON.parse(options.body):null,aborted:false};
              call.finish=data=>resolve({ok:true,json:async()=>data});
              options.signal?.addEventListener('abort',()=>{call.aborted=true;reject(new DOMException('aborted','AbortError'));});
              calls.push(call);
            });
          };
          window.finishPlan=i=>{
            const call=calls[i],eps=new URL(call.url,location.href).searchParams.get('episodes').split(',');
            call.finish({extras:[],rows:eps.map(ep=>({key:ep+'-SEG01',rel:ep+'.mp4',episode:ep,task:true,ok:true}))});
          };
        }''')
        page.add_script_tag(content=source)
        page.evaluate('''() => {
          Object.assign(testUI.S,{root:'project-a',page:'outputs',boot:{features:{post:true},semantics:{},kinds:{}},
            data:{meta:{title:'test'},resources:[],publication:{},running:{},tasks:
              Array.from({length:30},(_,i)=>({key:'v'+i,kind:'video',episode:'EP'+String(i+1).padStart(2,'0'),output:i+'.mp4',done:true}))}});
          testUI.outputs();
        }''')
        yield page
        assert not errors, errors
        browser.close()


def test_many_episode_changes_coalesce_and_close_discards_pending_plan(page):
    page.locator('[data-action="assemble"]').click()
    page.wait_for_function('calls.length===1')
    page.locator('[data-asm-ep="EP02"]').check()
    page.locator('[data-action="asm-all"]').click()
    assert page.evaluate('calls.length') == 1
    assert page.locator('[data-action="assemble-run"]').is_disabled()
    assert not page.locator('#dialog-close').is_disabled()
    page.evaluate('finishPlan(0)')
    page.wait_for_function('calls.length===2')
    assert len(page.evaluate("new URL(calls[1].url,location.href).searchParams.get('episodes').split(',')")) == 30
    page.evaluate('finishPlan(1)')
    page.wait_for_function('!testUI.S.asm.loading')
    assert page.locator('[data-asm-include]').count() == 30
    page.locator('[data-action="asm-refresh"]').click()
    page.wait_for_function('calls.length===3')
    page.locator('[data-action="asm-none"]').click()
    page.evaluate('finishPlan(2)')
    page.wait_for_function('!testUI.S.asm.loading')
    assert page.locator('[data-asm-include]').count() == 0
    assert page.locator('[data-action="assemble-run"]').is_disabled()
    page.locator('[data-asm-ep="EP01"]').check()
    page.wait_for_function('calls.length===4')
    page.keyboard.press('Escape')
    page.wait_for_function('testUI.S.asm===null')
    assert page.evaluate('calls[3].aborted')
    page.evaluate("testUI.dialog('other','<button id=other>Other operation</button>');calls[3].finish({rows:[],extras:[]});")
    page.locator('#other').click()
    assert page.locator('#dialog-title').inner_text() == 'other'


def test_cancel_specs_and_late_submission_never_close_another_dialog(page):
    page.locator('[data-action="assemble"]').click()
    page.evaluate('finishPlan(0)')
    page.wait_for_function('!testUI.S.asm.loading')
    page.locator('[data-action="assemble-run"]').click()
    page.wait_for_function('calls.length===2')
    assert page.evaluate('calls[1].url.endsWith("assemble/specs")')
    assert page.locator('[data-asm-ep="EP02"]').is_disabled()
    page.locator('#dialog-close').click()
    assert page.evaluate('calls[1].aborted')
    page.locator('[data-action="assemble"]').click()
    page.evaluate('finishPlan(2)')
    page.wait_for_function('!testUI.S.asm.loading')
    page.locator('[data-action="asm-fit"]').check()
    assert page.evaluate('testUI.S.asm.fit')
    page.locator('[data-action="assemble-run"]').click()
    page.wait_for_function('calls.length===4')
    assert page.evaluate('calls[3].body') == {'root': 'project-a', 'episodes': ['EP01'], 'items': ['EP01.mp4'], 'fit_mismatch': True}
    page.locator('#dialog-close').click()
    assert not page.evaluate('calls[3].aborted')
    page.evaluate("testUI.S.root='project-b';testUI.dialog('other','<button id=other>Other operation</button>');calls[3].finish({job_id:'job-a',episodes:['EP01'],count:1});")
    page.wait_for_function("testUI.S.watchJobs.has('job-a')")
    page.locator('#other').click()
    assert page.locator('#dialog').is_visible()
    assert page.locator('#dialog-title').inner_text() == 'other'
    assert page.evaluate('calls.length') == 4  # no synchronous full-project reload after submit


def test_plan_timeout_is_visible_and_can_retry_without_restart(page):
    page.evaluate('''() => {
      const original=setTimeout;window.realTimeout=original;
      window.setTimeout=(fn,delay,...args)=>original(fn,delay===30000?50:delay,...args);
    }''')
    page.locator('[data-action="assemble"]').click()
    page.wait_for_function('testUI.S.asm.error')
    assert '超时' in page.locator('#asm-status').inner_text()
    assert page.locator('[data-action="assemble-run"]').is_disabled()
    assert not page.locator('[data-action="asm-refresh"]').is_disabled()
    page.evaluate('window.setTimeout=realTimeout')
    page.locator('[data-action="asm-refresh"]').click()
    page.wait_for_function('calls.length===2')
    page.evaluate('finishPlan(1)')
    page.wait_for_function('!testUI.S.asm.loading')
    assert page.locator('[data-asm-include]').count() == 1
    assert not page.locator('[data-action="assemble-run"]').is_disabled()
    page.locator('#dialog-close').click()
    assert not page.locator('#dialog').is_visible()


def test_gallery_videos_do_not_all_read_shared_drive_until_played(page):
    requests = []
    page.on('request', lambda r: requests.append(r.url) if '/file?' in r.url else None)
    page.wait_for_timeout(200)
    assert page.locator('#output-list video').count() == 30
    assert not requests
    page.evaluate("document.querySelector('#output-list video').play().catch(()=>{})")
    page.wait_for_function("document.querySelector('#output-list video').networkState===3")
    assert len(requests) == 1
