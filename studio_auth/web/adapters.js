'use strict';
(() => {
 const button=document.createElement('button');button.id='adapter-library';button.textContent='服务商适配包';
 document.querySelector('#key-library').before(button);
 const page=document.createElement('section');page.id='adapter-manager';page.hidden=true;
 document.querySelector('main').append(page);
 const visible=()=>Boolean(csrf)&&location.hash==='#provider-adapters';
 let tab='routes',revision=0,selection={};
 function routeTable(active,routes,rules){
  if(!active)return '<p>发布适配包后即可设置线路。</p>';
  function selector(provider,app,label){
   const relayed=routes.some(r=>r.provider===provider.id && r.application===app);
   return `<td><select aria-label="${esc(provider.name)} · ${label}" data-route="${esc(provider.id)}" data-app="${app}">
    <option value="direct" ${relayed?'':'selected'}>客户端直连</option>
    <option value="relay" ${relayed?'selected':''}>服务器转发</option></select></td>`;
  }
  const rows=active.providers.map(p=>`<tr><th scope="row">${esc(p.name)}<small>${esc(p.id)}</small></th>
   ${selector(p,'batch','批量创作')}${selector(p,'studio','Studio')}</tr>`).join('');
  const options=active.providers.map(p=>`<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
  const labels={auto:'沿用适配器默认方式', client_native:'客户机 → 服务商临时存储',client_r2:'客户机 → 自有素材 R2',server_r2:'服务器 → 自有素材 R2'};
  const editor=options?`<section class="r2-group"><h3>转发任务的参考素材上传</h3>
    <form data-ref-form><label>应用<select name="application"><option value="batch">批量创作</option><option value="studio">Studio</option></select></label>
    <label>服务商<select name="provider">${options}</select></label>
    <label>模型 ID<input name="model" required maxlength="200" list="known-ref-models" placeholder="填写完整模型 ID"><datalist id="known-ref-models"></datalist></label>
    <label>上传位置与目的地<select name="mode">${Object.entries(labels).map(([k,v])=>`<option value="${k}">${v}</option>`).join('')}</select></label>
    <p class="route-state" data-route-state></p><p data-video-route role="status"></p><button type="submit" class="primary">保存素材线路</button></form>
    <p class="help">参考图和本地参考视频共用此设置。使用自有 R2 需要账号具备素材 R2 上传授权。</p>
    ${rules.length?`<ul>${rules.map(r=>`<li>${r.application==='studio'?'Studio':'批量创作'} · ${esc(r.provider)} · ${esc(r.model)} · ${esc(labels[r.mode])}</li>`).join('')}</ul>`:''}</section>`:'';
  return `${editor}<section class="r2-group"><h3>服务商连接方式</h3><p>修改后自动保存。客户端刷新配置后，新任务使用所选线路。旧版需升级才能使用已开启转发的服务商。</p>
   <div class="route-list"><table><thead><tr><th>服务商</th><th>批量创作</th><th>Studio</th></tr></thead><tbody>${rows}</tbody></table></div></section>`;
 }
 const error=e=>{const n=page.querySelector('[data-adapter-message]');if(n){n.textContent=e.message;n.dataset.error='true';}};
 async function render(note=''){
  if(!visible())return;
  const token=++revision;
  const d=await api('adapters');
  if(token!==revision||!visible())return;
  const active=d.bundles.find(b=>b.sha256===d.active);
  const cards=d.bundles.map(b=>`<article class="r2-group"><h3>${esc(b.version)} ${b.sha256===d.active?'· 已发布':''}</h3><p>${b.providers.length} 个服务商 · ${esc(new Date(b.created_at*1000).toLocaleString())}</p><details><summary>查看服务商</summary><p>${b.providers.map(p=>esc(p.name)+' ('+esc(p.id)+')').join('、')}</p><small>SHA-256：${esc(b.sha256)}</small></details>${b.sha256===d.active?'':`<button type="button" data-publish="${esc(b.sha256)}">发布此版本</button>`}</article>`).join('');
  page.innerHTML=`<a href="#accounts">← 返回账号管理</a><div class="adapter-heading"><h1>服务商适配包</h1><button type="button" data-refresh>刷新</button></div><p data-adapter-message role="status">${esc(note)}</p><div class="actions" role="tablist" aria-label="适配包管理">${[['current','当前发布'],['routes','服务商线路'],['import','导入版本'],['history','版本历史']].map(([id,label])=>`<button type="button" role="tab" aria-selected="${tab===id}" data-tab="${id}" class="${tab===id?'primary':''}">${label}</button>`).join('')}</div><section ${tab==='current'?'':'hidden'}><div class="r2-group"><h3>${active?esc(active.version):'尚未发布适配包'}</h3><p>${active?`当前包含 ${active.providers.length} 个服务商。客户端登录或刷新后台配置时更新。`:'先导入完整适配包，再在版本历史中发布。旧版客户端保持原加载方式。'}</p><p class="help">账号通过 Key 库分配服务商和模型；显示名称沿用你为 Key 设置的名称。每个客户端只领取获授权的适配器及其依赖。</p></div><div class="r2-group"><p>在“服务商线路”中为批量创作和 Studio 分别设置每家服务商的连接方式。</p><p class="help">已有实例继续使用领取时的代码；新实例使用当前发布版本。回退可在版本历史重新发布旧包。</p></div></section><section ${tab==='routes'?'':'hidden'}>${routeTable(active,d.routes||[],d.reference_routes||[])}</section><section ${tab==='import'?'':'hidden'}><div class="r2-import"><label>导入适配包 JSON<input type="file" accept=".json" data-import></label><small>导入只登记，点击“发布此版本”才生效。最多 2 MB。</small></div><div class="r2-group"><p>适配包包含在客户端执行的 Python 代码。只上传你审查过的包，不放 Key、config.json 或其他私密文件。</p><p class="help">包内需要包含全部当前使用的服务商。需要新运行库或新协议的适配器仍需升级客户端。</p></div></section><section ${tab==='history'?'':'hidden'}>${cards||'<p class="muted">暂无导入记录。</p>'}</section>`;
  page.querySelector('[data-refresh]').onclick=()=>render().catch(error);
  const refForm=page.querySelector('[data-ref-form]');
  if(refForm){
   const f=refForm.elements;
   if(selection.application)f.application.value=selection.application;
   if(active.providers.some(p=>p.id===selection.provider)){
    f.provider.value=selection.provider;f.model.value=selection.model;
   }
   const rules=d.reference_routes||[];
   function showVideoRoute(){
    const target=refForm.querySelector('[data-video-route]');
    target.hidden=f.provider.value==='cangyuan'&&f.model.value.trim()==='doubao-seedream-5-5-261028';
    target.textContent=f.mode.value==='client_r2'?'参考视频由客户机上传到自有 R2。':
     f.mode.value==='server_r2'?'参考视频经转发服务器上传到自有 R2，占用服务器出口带宽。':
     '该服务商的视频需走 R2。需要使用本地参考视频时，请选择 R2 线路并保存。';
   }
   f.mode.onchange=showVideoRoute;
   function showPolicy(){
    const application=f.application.value,provider=f.provider.value,model=f.model.value.trim();
    selection={application,provider,model};
    const selected=rules.find(r=>r.application===application&&r.provider===provider&&r.model===model);
    const native=provider==='cangyuan'&&model==='doubao-seedream-5-5-261028';
    for(const option of f.mode.options){
     option.disabled=option.value==='client_native'?!native:native&&option.value!=='auto';
    }
    f.mode.value=selected?.mode||'auto';
    showVideoRoute();
    const relay=d.routes.some(r=>r.application===application&&r.provider===provider);
    refForm.querySelector('[data-route-state]').textContent=relay?'当前使用服务器转发，保存并刷新客户端后对新任务生效。':'当前使用客户端直连。可预设素材线路，切换到服务器转发后生效。';
   }
   function updateModels(){
    const models=new Set(rules.filter(r=>r.provider===f.provider.value).map(r=>r.model));
    if(f.provider.value==='cangyuan')models.add('doubao-seedream-5-5-261028');
    refForm.querySelector('datalist').replaceChildren(...Array.from(models,m=>new Option(m,m)));
    showPolicy();
   }
   f.application.onchange=showPolicy;
   f.provider.onchange=()=>{f.model.value='';updateModels();};
   f.model.oninput=showPolicy;
   updateModels();
   refForm.onsubmit=async e=>{
    e.preventDefault();
    const application=f.application.value,provider=f.provider.value;
    const submit=refForm.querySelector('button');submit.disabled=true;
    try{
     await api('adapters/reference-route',{application,provider,model:refForm.elements.model.value.trim(),mode:refForm.elements.mode.value,sha256:d.active});
     await render('参考素材线路已保存。');
    }catch(e){error(e);}finally{submit.disabled=false;}
   };
  }
  page.querySelectorAll('[data-route]').forEach(select=>select.onchange=async()=>{
   const previous=select.querySelector('option[selected]').value;
   select.disabled=true;
   try{
    await api('adapters/route',{provider:select.dataset.route,application:select.dataset.app,mode:select.value,sha256:d.active});
    await render('线路已保存，客户端刷新配置后生效。');
   }catch(e){select.value=previous;error(e);}finally{select.disabled=false;}
  });
  page.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>{tab=b.dataset.tab;render().catch(error);});
  page.querySelector('[data-import]').onchange=async e=>{const f=e.target.files[0];if(!f)return;e.target.disabled=true;try{if(f.size>2097152)throw Error('适配包最多 2 MB');const bundle=JSON.parse(await f.text());const r=await api('adapters/import',{bundle});tab='history';await render(`已导入 ${r.version}，尚未发布。`);}catch(e){error(e);}finally{e.target.disabled=false;e.target.value='';}};
  page.querySelectorAll('[data-publish]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api('adapters/publish',{sha256:b.dataset.publish});tab='current';await render('已发布。客户端登录或刷新后台配置后获取。');}catch(e){error(e);}finally{b.disabled=false;}});
 }
 function route(){
  ++revision;
  page.hidden=!visible();
  if(page.hidden){selection={};page.replaceChildren();return;}
  page.innerHTML='<a href="#accounts">← 返回账号管理</a><p data-adapter-message role="status">正在读取服务商适配包…</p>';
  render().catch(error);
 }
 button.onclick=()=>{location.hash='provider-adapters';};
 window.addEventListener('hashchange',route);
 window.addEventListener('studio-admin-auth',route);
 route();
})();
