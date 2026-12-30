"""Switching between the standard prompt editor and same-task screenshot mode."""
import re
from pathlib import Path

import pytest


@pytest.fixture
def page():
    playwright = pytest.importorskip('playwright.sync_api')
    web = Path(__file__).resolve().parents[1] / 'web'
    html = re.sub(r'<script.*?</script>', '', (web/'agent.html').read_text(encoding='utf-8'))
    source = (web/'agent.js').read_text(encoding='utf-8').replace(
        'safe(async()=>{await window.StudioLogin.ready;await reloadBoot();render();tick();await refreshCloudConfiguration();})();',
        'window.ui={S,renderDetail,dialog,editPrompt};')
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 1200, 'height': 640})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.route('**/*', lambda r: r.fulfill(body=html, content_type='text/html')
                   if r.request.url == 'http://studio.test/' else r.abort())
        page.goto('http://studio.test/')
        page.add_style_tag(content=(web/'agent.css').read_text(encoding='utf-8'))
        page.add_script_tag(content=source)
        page.evaluate("""() => {
          window.task={key:'EP03-SEG01',kind:'video',done:true,output:'clip.mp4',dependencies:[],missing_selection:[],
            handoff_refs:[{file_ref:'board.png',sheet_id:'交接图',image_n:1}],
            reference_images:Array.from({length:8},(_,i)=>({file_ref:i+'.png',asset_id:'角色'+i,image_n:i+2})),
            reference_videos:[{name:'动作',url:'https://example.invalid/1.mp4'}],
            reference_audios:[{name:'原声',file_ref:'voice.wav'}]};
          window.promptData={key:task.key,revision:'r0003',output:task.output,version:'v1',
            text:'场景描述。'.repeat(500),affected:[task]};
          window.saved=[];
          window.fetch=async (url,options={})=>{
            if(options.method==='POST')saved.push(JSON.parse(options.body));
            return {ok:true,json:async()=>options.method==='POST'?{error:'版本已更新'}:promptData};
          };
          document.querySelector('#main').innerHTML='<aside id="resource-detail"></aside>';
          Object.assign(ui.S,{root:'project',detail:'clip',page:'production',boot:{semantics:{},kinds:{}},
            data:{publication:{revision:'r0003'},tasks:[task],failures:[],
              resources:[{id:'clip',task_key:task.key,name:'分段',episodes:['EP03']}]}});
          ui.renderDetail();
        }""")
        page.set_default_timeout(5000)
        yield page
        assert not errors, errors
        browser.close()


def test_standard_editor_and_screenshot_mode_share_the_same_draft_and_video(page):
    page.evaluate("window.video=document.querySelector('#resource-detail video')")
    page.click('[data-action=prompt]')
    field = page.locator('#prompt-edit')
    field.wait_for()
    assert page.evaluate("video===document.querySelector('#resource-detail video')")
    assert page.is_visible('label[for=prompt-edit]')
    assert page.is_visible('.rv-prompt-save>.rv-notice')
    assert not page.is_visible('#prompt-media')
    assert not page.locator('#prompt-media *').count()
    assert page.locator('#dialog-bar button:visible').all_text_contents() == ['截图模式','关闭']
    dialog = page.locator('#dialog')
    normal = dialog.bounding_box()
    assert normal['width'] <= 980 and abs(normal['x']*2+normal['width']-1200) < 2
    assert abs(normal['y']*2+normal['height']-640) < 2
    field.fill('片段修改')
    assert page.is_visible('#prompt-draft')
    page.evaluate("window.field=document.querySelector('#prompt-edit');field.setSelectionRange(1,3)")
    page.click('#prompt-capture')
    assert page.locator('#dialog-bar button:visible').all_text_contents() == ['退出截图模式','关闭']
    assert page.get_attribute('#prompt-capture','aria-expanded') == 'true'
    assert page.evaluate("video===document.querySelector('#prompt-media video') && video.controls")
    assert page.evaluate("field===document.querySelector('#prompt-edit') && !field.readOnly")
    assert field.input_value() == '片段修改'
    assert page.is_visible('#prompt-draft')
    assert page.is_visible('[data-action=save-prompt]')
    assert not page.is_visible('.rv-prompt-save>.rv-notice')
    assert page.locator('#prompt-media figcaption').all_text_contents() == [f'图 {i}' for i in range(1,10)]
    assert page.locator('#prompt-media figure img').first.get_attribute('alt') == '交接图'
    assert '视频 1 · 动作' in page.inner_text('#prompt-media')
    assert '音频 1 · 原声' in page.inner_text('#prompt-media')
    panel = page.locator('#dialog-window')
    start = panel.bounding_box()
    assert start['x'] + start['width'] < page.locator('#prompt-media').bounding_box()['x']
    assert panel.evaluate('e=>getComputedStyle(e).resize') == 'none'
    assert not page.locator('#prompt-reset').count()
    bar = page.locator('#dialog-title').bounding_box()
    page.mouse.move(bar['x']+12,bar['y']+10)
    page.mouse.down()
    page.mouse.move(bar['x']+132,bar['y']+25)
    page.mouse.up()
    assert panel.bounding_box() == start
    field.fill('同屏修改')
    page.click('#prompt-capture')
    assert dialog.bounding_box() == normal
    assert page.is_visible('.rv-prompt-save>.rv-notice')
    assert not page.is_visible('#prompt-media')
    assert page.get_attribute('#prompt-capture','aria-expanded') == 'false'
    assert page.evaluate("video===document.querySelector('#resource-detail video')")
    assert field.input_value() == '同屏修改'
    assert page.evaluate('saved') == []
    page.click('#prompt-capture')
    assert page.locator('#prompt-media video').count() == 1
    assert page.locator('#prompt-media figure').count() == 9
    page.click('[data-action=save-prompt]')
    page.wait_for_selector('#prompt-edit-error')
    assert page.evaluate('saved') == [dict(root='project',key='EP03-SEG01',version='v1',text='同屏修改')]
    page.click('#prompt-capture')
    assert page.is_visible('#prompt-edit-error')
    page.click('#prompt-capture')
    page.keyboard.press('Escape')
    page.wait_for_selector('#resource-detail video', state='attached')
    assert page.evaluate("video===document.querySelector('#resource-detail video')")
    page.click('[data-action=prompt]')
    page.wait_for_selector('#prompt-edit')
    assert not page.is_visible('#prompt-media')
    assert page.inner_text('#prompt-capture') == '截图模式'
    page.click('#prompt-capture')
    page.evaluate("ui.dialog('其他窗口','普通内容')")
    assert not page.is_visible('#prompt-media') and not page.is_visible('#prompt-capture')
    assert page.evaluate("video===document.querySelector('#resource-detail video')")
    assert not page.locator('#dialog.rv-prompt-capture').count()


def test_image_preview_resizes_and_never_pairs_stale_results(page):
    page.evaluate("""() => {
      Object.assign(task,{kind:'asset',output:'asset.png',handoff_refs:[],reference_images:[],
        reference_videos:[],reference_audios:[]});
      promptData.output=task.output;
      ui.renderDetail();
    }""")
    page.click('[data-action=prompt]')
    assert not page.is_visible('#prompt-media')
    page.click('#prompt-capture')
    page.wait_for_selector('.rv-prompt-result img', state='attached')
    assert 'asset.png' in page.get_attribute('.rv-prompt-result img','src')
    assert not page.locator('#prompt-media figure').count()
    page.fill('#prompt-edit','未保存的内容')
    page.set_viewport_size({'width':390,'height':780})
    page.wait_for_function("document.querySelector('#dialog-window').getBoundingClientRect().right<=390")
    assert page.input_value('#prompt-edit') == '未保存的内容'
    page.click('#dialog-close')
    page.evaluate("promptData.revision='r0004'")
    page.click('[data-action=prompt]')
    page.wait_for_selector('#prompt-edit')
    assert not page.is_visible('#prompt-media')
    assert '材料版本已变化' in page.inner_text('#dialog-body')
    assert not page.is_visible('#prompt-capture')
    page.click('#dialog-close')
    page.evaluate("promptData.revision='r0003';task.done=false;ui.renderDetail()")
    page.click('[data-action=prompt]')
    page.wait_for_selector('#prompt-edit')
    assert not page.is_visible('#prompt-media')
    assert not page.is_visible('#prompt-capture')
    assert page.is_visible('[data-action=save-prompt]')


def test_prompt_reference_order_and_capture_close(page):
    page.set_viewport_size({'width':1024,'height':700})
    page.evaluate("""() => {
      task.reference_images.reverse();
      task.reference_images.push({file_ref:'board.png',image_n:10});
      ui.renderDetail();
    }""")
    page.click('[data-action=prompt]')
    page.click('#prompt-capture')
    assert page.locator('#prompt-media figure img').evaluate_all("els=>els.map(e=>e.alt)") == [
        '交接图', *['角色'+str(i) for i in range(8)]]
    assert page.locator('#prompt-media .rv-prompt-refs').evaluate("e=>e.scrollHeight<=e.clientHeight+1")
    page.click('#dialog-close')
    assert page.evaluate("document.querySelector('#resource-detail video').controls")
    page.evaluate("""() => {
      delete task.handoff_refs;
      task.storyboard_ref='old.png';task.aux_reference='tail.png';task.reference_images=[];
      ui.renderDetail();
    }""")
    page.click('[data-action=prompt]')
    page.wait_for_selector('#prompt-edit')
    assert not page.locator('#prompt-edit').evaluate('e=>e.readOnly')
    page.click('#prompt-capture')
    assert page.locator('#prompt-media figure img').evaluate_all(
        "els=>els.map(e=>new URL(e.src).searchParams.get('rel'))") == ['old.png','tail.png']
    page.click('#dialog-close')
    page.set_viewport_size({'width':1200,'height':640})
    page.evaluate("""() => {
      task.handoff_refs=[];
      task.reference_images=Array.from({length:30},(_,i)=>({file_ref:i+'.png',image_n:i+1}));
      ui.renderDetail();
    }""")
    page.click('[data-action=prompt]')
    page.click('#prompt-capture')
    assert page.locator('#prompt-media figure').count() == 30
    assert page.locator('.rv-prompt-refs').evaluate('e=>e.scrollHeight<=e.clientHeight+1')
    assert page.locator('#prompt-edit').evaluate('e=>{e.scrollTop=200;return e.scrollTop>0}')
