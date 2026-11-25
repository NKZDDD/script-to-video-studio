"""Cold loading, stale feedback and explicit refresh in the actual client UI."""
import re
from pathlib import Path
import pytest


@pytest.fixture
def page():
    playwright = pytest.importorskip('playwright.sync_api')
    root = Path(__file__).resolve().parents[1]
    source = (root/'web/agent.js').read_text(encoding='utf-8').replace(
        'safe(async()=>{await window.StudioLogin.ready;await reloadBoot();render();tick();await refreshCloudConfiguration();})();',
        'window.testUI={S,render,loadProject,refreshProjectView};')
    html = re.sub(r'<script.*?</script>', '', (root/'web/agent.html').read_text(encoding='utf-8'))
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(channel='msedge', headless=True)
        page = browser.new_page(viewport={'width': 1280, 'height': 850})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.route('**/*', lambda r: r.fulfill(status=200, body=html, content_type='text/html')
                   if r.request.url == 'http://studio.test/' else r.abort())
        page.goto('http://studio.test/')
        page.add_style_tag(content=(root/'web/agent.css').read_text(encoding='utf-8'))
        page.add_script_tag(content=source)
        yield page
        assert not errors, errors
        browser.close()


def test_project_loading_stale_status_and_manual_refresh(page):
    page.evaluate("""() => {
      window.urls=[];
      window.data={root:'p',refresh:{ready:false,state:'refreshing',checked_at:0}};
      window.fetch=async url=>{urls.push(url);return {ok:true,json:async()=>structuredClone(data)};};
      Object.assign(testUI.S,{root:'p',page:'production',boot:{features:{},semantics:{CHAR:'人物身份'},kinds:{asset:'人物身份'},capabilities:[],retry:0}});
    }""")
    page.evaluate('testUI.loadProject()')
    assert page.locator('#project-refresh').inner_text().startswith('正在后台读取项目')
    assert page.locator('#resource-tree').count() == 0
    assert 'incremental=1' in page.evaluate('urls[0]')
    page.evaluate("""async() => {
      window.data={root:'p',refresh:{ready:true,state:'ready',checked_at:1800000000},
        meta:{title:'共享盘刷新测试'},tasks:[],resources:[],production:{},publication:{revision:'r1',errors:[]},jobs:[],failures:[],running:{}};
      await testUI.loadProject();
    }""")
    assert page.locator('#resource-tree').count() == 1
    assert '上次确认' in page.locator('#project-refresh').inner_text()
    page.locator('#project-refresh button').click()
    page.wait_for_function("urls.at(-1).includes('refresh=1')")
    assert 'force=1' not in page.evaluate('urls.at(-1)')
    page.evaluate("""async() => {
      data.refresh={ready:true,state:'retrying',stale:true,checked_at:1800000000};
      const previous=await testUI.loadProject('p',false,true);testUI.refreshProjectView(previous);
    }""")
    assert '自动重试' in page.locator('#project-refresh').inner_text()
    assert page.locator('#project-refresh .is-error').count() == 0
    assert not page.locator('[data-action="select-visible"]').is_disabled()
    page.evaluate("""async() => {
      data.refresh={ready:true,state:'error',stale:true,checked_at:1800000000,failure:{reason:'access_denied'}};
      const previous=await testUI.loadProject('p',false,true);testUI.refreshProjectView(previous);
    }""")
    assert '保留上次确认' in page.locator('#project-refresh').inner_text()
    assert '访问被拒绝' in page.locator('#project-refresh').inner_text()
    assert page.locator('#resource-tree').count() == 1
    assert not page.locator('[data-action="select-visible"]').is_disabled()


def test_pending_filters_match_badges_selection_and_counts(page):
    page.evaluate("""() => {
      const tasks=['ready','blocked','running','failed','submitted','done'].map(key=>({
        key,kind:'asset',selected:true,done:key==='done',submitted:key==='submitted',
        dependencies:key==='blocked'?['upstream']:[],missing_selection:key==='blocked'?['upstream']:[],
        output:key+'.png',params:{}}));
      Object.assign(testUI.S,{root:'p',page:'production',boot:{features:{},kinds:{},semantics:{CHAR:'人物身份'},retry:0},
        data:{root:'p',meta:{title:'筛选'},publication:{revision:'r1',errors:[]},production:{},jobs:[],tasks,
          resources:tasks.map(t=>({id:t.key,task_key:t.key,name:t.key,semantic:'CHAR',episodes:[]})),
          running:{running:{state:'running'}},failures:[{target:'failed'}]}});
      testUI.render();
    }""")
    for label,key in [('待依赖','blocked'),('待生产','ready')]:
        page.locator('#asset-status').select_option(label)
        assert page.evaluate('testUI.S.visibleKeys') == [key]
        assert page.locator('#resource-tree .rv-badge').text_content() == label
        assert page.locator('#resource-tree .rv-warn').count() == int(key == 'blocked')
    assert '1 项待生产 · 1 项待依赖 · 1 项可复用' in page.locator('#plan-summary').inner_text()


def test_model_choice_survives_polls_and_rapid_edits(page):
    page.evaluate("""async() => {
      window.serverData={root:'p',meta:{title:'共享盘项目'},refresh:{ready:true,state:'refreshing'},
        production:{asset:{provider:'cy',model:'old',concurrency:1}},tasks:[],resources:[],
        publication:{revision:'r1',errors:[]},jobs:[],failures:[],running:{}};
      Object.assign(testUI.S,{root:'p',page:'production',boot:{features:{},semantics:{},kinds:{asset:'资产图'},
        capabilities:[{id:'cy',name:'CY',supports:['image'],image:{models:['old','new','last']}}],retry:0}});
      window.writes=[];window.previews=[];
      window.fetch=async(url,options={})=>{
        const response=value=>({ok:!value.error,json:async()=>structuredClone(value)});
        if(url.endsWith('/production-settings')){
          const project=serverData, row=JSON.parse(options.body).settings.asset;
          return new Promise(resolve=>writes.push({model:row.model,finish:(ok=true)=>{
            if(ok)project.production.asset=row;
            resolve(response(ok?{settings:{asset:row}}:{error:'设置写入失败'}));
          }}));
        }
        if(url.endsWith('/preview')){
          previews.push(serverData.production.asset.model);
          return response({rows:[],blocked:[],todo:1});
        }
        const snapshot=structuredClone(serverData);
        if(window.holdRead){window.holdRead=false;await new Promise(r=>window.releaseRead=r);}
        return response(snapshot);
      };
      window.poll=async()=>{
        const previous=await testUI.loadProject('p',false,true);
        if(previous)testUI.refreshProjectView(previous);
      };
      await testUI.loadProject();
    }""")
    model = page.locator('#production-services [data-kind="asset"] input[data-setting="model"]')

    def choose(name):
        model.fill(name)
        model.press('Tab')
        page.evaluate('document.activeElement.blur()')

    # A poll already in flight, another during saving, and two edits to the same row.
    page.evaluate('() => {window.holdRead=true;window.oldPoll=poll();}')
    choose('new')
    page.wait_for_function('writes.length===1')
    choose('last')
    page.evaluate('poll()')
    assert model.input_value() == 'last'
    page.locator('[data-action="preview"]').click()
    assert page.evaluate('previews') == []
    page.evaluate('writes[0].finish()')
    page.wait_for_function('writes.length===2')
    assert model.input_value() == 'last'
    page.evaluate('writes[1].finish()')
    page.wait_for_function('previews.length===1')
    page.evaluate('async()=>{releaseRead();await oldPoll;}')
    assert page.evaluate('previews') == ['last']
    assert model.input_value() == 'last'

    choose('invalid')
    page.wait_for_function('writes.length===3')
    page.evaluate('writes[2].finish(false)')
    page.wait_for_function("document.querySelector('#message').textContent.includes('设置写入失败')")
    assert model.input_value() == 'last'
    page.evaluate("async()=>{serverData.production.asset.model='external';await poll();}")
    assert model.input_value() == 'external'

    page.locator('[data-action="provider-chain"]').click()
    page.locator('[data-action="route-add"]').click()
    backup = page.locator('[data-route-index="1"] input[data-setting="model"]')
    backup.fill('new')
    backup.press('Tab')
    page.locator('[data-action="route-save"]').click()
    page.wait_for_function('writes.length===4')
    page.evaluate('writes[3].finish()')
    page.wait_for_function("!document.querySelector('#dialog').open")
    assert page.evaluate('serverData.production.asset.fallbacks[0].model') == 'new'
    assert 'new' in page.locator('#production-services .rv-actions small').inner_text()

    choose('project-a-only')
    page.wait_for_function('writes.length===5')
    page.evaluate("""async()=>{
      testUI.S.root='project-b';
      serverData={...serverData,root:'project-b',production:{asset:{provider:'cy',model:'project-b-model',concurrency:1}}};
      await testUI.loadProject();
      writes[4].finish();
    }""")
    assert model.input_value() == 'project-b-model'
