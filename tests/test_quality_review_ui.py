"""Exercise production review/filter/reroll using real browser events, mocked I/O."""
import re
from pathlib import Path

import pytest


def test_production_review_filter_and_exact_batch_reroll(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    root = Path(__file__).resolve().parents[1]
    source = (root / "web/agent.js").read_text(encoding="utf-8")
    startup = "safe(async()=>{await window.StudioLogin.ready;await reloadBoot();render();tick();await refreshCloudConfiguration();})();"
    assert startup in source
    source = source.replace(startup, "window.testUI={S,production,loadProject,matchedResources};")
    html = re.sub(r"<script.*?</script>", "", (root / "web/agent.html").read_text(encoding="utf-8"))
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 950})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("**/*", lambda r: r.fulfill(status=200, body=html, content_type="text/html")
                   if r.request.url == "http://studio.test/" else r.abort())
        page.goto("http://studio.test/")
        page.add_style_tag(content=(root / "web/agent.css").read_text(encoding="utf-8"))
        page.evaluate("document.querySelector('#login-screen')?.remove()")
        page.add_script_tag(content=source)
        page.evaluate("""() => {
          window.calls=[];window.prompts=[];window.confirm=msg=>{prompts.push(msg);return true;};
          window.serverData={root:'project-a',meta:{title:'人工质检测试'},production:{},publication:{revision:'r1',errors:[]},jobs:[],failures:[],running:{QA_busy:{state:'running'}}};
          serverData.tasks=['QA_parent','QA_child','QA_hidden','QA_pending','QA_busy'].map(key=>({key,
            kind:key==='QA_child'?'handoff':'asset',output:'images/'+key+'.png',done:key!=='QA_pending',
            selected:key==='QA_hidden',rejected:key==='QA_child'||key==='QA_busy',missing_selection:[],dependencies:[],params:{}}));
          serverData.resources=serverData.tasks.map(t=>({id:t.key,task_key:t.key,name:t.key,semantic:t.kind==='handoff'?'HANDOFF':'CHAR',
            parent_id:t.key==='QA_child'?'QA_parent':null,episodes:['EP01']}));
          window.fetch=async(url,options={})=>{
            const body=options.body?JSON.parse(options.body):null;calls.push({url,body});let result={ok:true};
            if(url.endsWith('/quality-review')){
              if(window.holdReview)await new Promise(resolve=>window.releaseReview=resolve);
              if(window.failReview)return {ok:false,json:async()=>({error:'测试：保存失败'})};
              serverData.tasks.find(t=>t.key===body.key).rejected=body.rejected;
              result={ok:true,key:body.key,rejected:body.rejected};
            }
            if(url.endsWith('/selections')){
              if(window.holdSelection)await new Promise(resolve=>window.releaseSelection=resolve);
              for(const t of serverData.tasks)if(t.key in body.changes)t.selected=body.changes[t.key];
              result.selections=Object.fromEntries(serverData.tasks.map(t=>[t.key,t.selected]));
            }
            if(url.includes('/project?'))result=structuredClone(serverData);
            if(url.endsWith('/reroll')){
              result={ok:true,items:body.keys.map(key=>({key,backup:key+'.bak'})),job_id:'test-batch'};
              for(const key of body.keys){const t=serverData.tasks.find(t=>t.key===key);t.done=false;t.selected=false;}
            }
            return {ok:true,json:async()=>result};
          };
          const s=testUI.S;s.root='project-a';s.page='production';s.filters.asset='QA_';
          s.boot={features:{},semantics:{CHAR:'人物身份',HANDOFF:'独立交接图'},kinds:{asset:'人物身份',handoff:'独立交接图',video:'分段视频'},capabilities:[],retry:0};
          s.data=structuredClone(serverData);testUI.production();
        }""")
        review = lambda key: page.locator(f'#resource-tree [data-action="quality-review"][data-key="{key}"]')
        assert review("QA_pending").count() == 0
        assert review("QA_busy").is_disabled()
        page.evaluate("window.holdReview=true")
        review("QA_parent").click()
        page.wait_for_function("typeof releaseReview==='function'")
        assert review("QA_parent").is_disabled()
        assert not page.locator('#asset-rejected').is_disabled()
        page.evaluate("() => {window.holdReview=false;releaseReview();}")
        page.wait_for_function("testUI.S.data.tasks[0].rejected===true")
        assert review("QA_parent").inner_text() == "不合格 ×"
        page.evaluate("async()=>{await testUI.loadProject();}")
        assert review("QA_parent").get_attribute('aria-pressed') == 'true'

        # Failure must leave the confirmed mark intact, with an actionable error.
        page.evaluate("window.failReview=true")
        review("QA_parent").click()
        page.wait_for_function("document.querySelector('#message').textContent.includes('保存失败')")
        assert review("QA_parent").get_attribute('aria-pressed') == 'true'
        page.evaluate("window.failReview=false")
        review("QA_parent").click()
        page.wait_for_function("testUI.S.data.tasks[0].rejected===false")

        page.locator('#asset-rejected').check()
        assert page.evaluate("testUI.S.visibleKeys") == ['QA_child', 'QA_busy']
        assert page.locator('#resource-tree input[data-key="QA_parent"]').count() == 0
        # Ancestors can label a group without entering the filtered selection.
        assert 'QA_parent' in page.locator('#resource-tree').inner_text()
        page.locator('#asset-type').select_option('handoff')
        assert page.evaluate("testUI.S.visibleKeys") == ['QA_child']
        page.locator('#asset-type').select_option('')
        for mode in ['type-episode', 'episode', 'disk', 'family']:
            page.locator('#tree-mode').select_option(mode)
            assert set(page.evaluate("testUI.S.visibleKeys")) == {'QA_child', 'QA_busy'}
        page.locator('#asset-rejected').uncheck()
        assert len(page.evaluate("testUI.S.visibleKeys")) == 5
        page.locator('#asset-rejected').check()
        page.evaluate("window.holdSelection=true")
        page.locator('[data-action="select-visible"]').click()
        page.wait_for_function("typeof releaseSelection==='function'")
        assert '（1）' in page.locator('[data-action="reroll-selected"]').inner_text()
        page.evaluate("document.querySelector('#message').hidden=true")
        page.locator('[data-action="detail"][data-id="QA_child"]').click()
        assert page.locator('#resource-detail [data-action="quality-review"]').inner_text() == '不合格 ×'
        page.screenshot(path=str(tmp_path / 'quality-review-production.png'), full_page=True)
        print('Quality review screenshot:', tmp_path / 'quality-review-production.png')
        page.set_viewport_size({'width': 640, 'height': 900})
        assert page.locator('#asset-rejected').is_visible()
        page.screenshot(path=str(tmp_path / 'quality-review-mobile.png'), full_page=True)
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
        page.set_viewport_size({'width': 1400, 'height': 950})
        page.locator('[data-action="reroll-selected"]').click()
        assert not page.evaluate("calls.some(x=>x.url.endsWith('/reroll'))")
        page.evaluate("releaseSelection()")
        page.wait_for_function("calls.some(x=>x.url.endsWith('/reroll'))")
        assert page.evaluate("calls.find(x=>x.url.endsWith('/reroll')).body") == {
            'root': 'project-a', 'keys': ['QA_child']}
        page.wait_for_function("!testUI.S.data.tasks.find(t=>t.key==='QA_child').done")
        assert review('QA_child').inner_text() == '不合格 ×'
        assert page.locator('[data-action="reroll-selected"]').is_disabled()
        assert page.evaluate("testUI.S.data.tasks.find(t=>t.key==='QA_hidden').selected")
        assert '筛选隐藏项' in page.evaluate('prompts[0]')
        review('QA_child').click()
        page.wait_for_function("!testUI.S.visibleKeys.includes('QA_child')")
        assert not errors, errors
        browser.close()
