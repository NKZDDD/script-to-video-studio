"""Cold loading, stale feedback and explicit refresh in the actual client UI."""
import re
from pathlib import Path
import pytest


def test_project_loading_stale_status_and_manual_refresh(tmp_path):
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
        assert not errors, errors
        browser.close()
