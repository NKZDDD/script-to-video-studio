'use strict';
(() => {
 const button=document.createElement('button');button.id='adapter-library';button.textContent='服务商适配包';
 document.querySelector('#key-library').before(button);
 const dialog=document.createElement('dialog');dialog.className='r2-dialog';dialog.id='adapter-manager';document.body.append(dialog);
 let tab='current';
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
  const options=routes.map(r=>`<option value="${esc(r.application+'/'+r.provider)}">${r.application==='studio'?'Studio':'批量创作'} · ${esc(active.providers.find(p=>p.id===r.provider)?.name||r.provider)}</option>`).join('');
  const labels={auto:'沿用适配器默认方式', client_native:'客户机 → 服务商临时存储',client_r2:'客户机 → 自有素材 R2',server_r2:'服务器 → 自有素材 R2'};
  const editor=options?`<section class="r2-group"><h3>转发任务的参考图上传</h3>
    <form data-ref-form><label>应用与服务商<select name="route">${options}</select></label>
    <label>模型 ID<input name="model" required maxlength="200" list="known-ref-models" placeholder="填写完整模型 ID"><datalist id="known-ref-models"><option value="doubao-seedream-5-5-261028"></datalist></label>
    <label>上传位置与目的地<select name="mode">${Object.entries(labels).map(([k,v])=>`<option value="${k}">${v}</option>`).join('')}</select></label>
    <button type="submit">保存参考图线路</button></form>
    <p class="help">CY 豆包可由客户机上传到服务商；自有 R2 适用于能接收公网图片链接的模型，需要账号的素材 R2 授权。选默认方式可移除该模型的设置。</p>
    ${rules.length?`<ul>${rules.map(r=>`<li>${r.application==='studio'?'Studio':'批量创作'} · ${esc(r.provider)} · ${esc(r.model)} · ${esc(labels[r.mode])}</li>`).join('')}</ul>`:''}</section>`:'';
  return `<p>修改后自动保存。客户端刷新配置后，新任务使用所选线路。旧版需升级才能使用已开启转发的服务商。</p>
   <div class="route-list"><table><thead><tr><th>服务商</th><th>批量创作</th><th>Studio</th></tr></thead><tbody>${rows}</tbody></table></div>${editor}`;
 }
 const error=e=>{const n=dialog.querySelector('[data-adapter-message]');if(n){n.textContent=e.message;n.dataset.error='true';}};
 async function render(note=''){
  const d=await api('adapters'),active=d.bundles.find(b=>b.sha256===d.active);
  const cards=d.bundles.map(b=>`<article class="r2-group"><h3>${esc(b.version)} ${b.sha256===d.active?'· 已发布':''}</h3><p>${b.providers.length} 个服务商 · ${esc(new Date(b.created_at*1000).toLocaleString())}</p><details><summary>查看服务商</summary><p>${b.providers.map(p=>esc(p.name)+' ('+esc(p.id)+')').join('、')}</p><small>SHA-256：${esc(b.sha256)}</small></details>${b.sha256===d.active?'':`<button type="button" data-publish="${esc(b.sha256)}">发布此版本</button>`}</article>`).join('');
  dialog.innerHTML=`<div class="r2-header"><div><small>RESPECT STUDIO</small><h2>服务商适配包</h2></div><button type="button" data-close aria-label="关闭">×</button></div><div class="r2-body"><div class="actions" role="tablist" aria-label="适配包管理">${[['current','当前发布'],['routes','服务商线路'],['import','导入版本'],['history','版本历史']].map(([id,label])=>`<button type="button" role="tab" aria-selected="${tab===id}" data-tab="${id}" class="${tab===id?'primary':''}">${label}</button>`).join('')}</div><section ${tab==='current'?'':'hidden'}><div class="r2-group"><h3>${active?esc(active.version):'尚未发布适配包'}</h3><p>${active?`当前包含 ${active.providers.length} 个服务商。客户端登录或刷新后台配置时更新。`:'先导入完整适配包，再在版本历史中发布。旧版客户端保持原加载方式。'}</p><p class="help">账号通过 Key 库分配服务商和模型；显示名称沿用你为 Key 设置的名称。每个客户端只领取获授权的适配器及其依赖。</p></div><div class="r2-group"><p>在“服务商线路”中为批量创作和 Studio 分别设置每家服务商的连接方式。</p><p class="help">已有实例继续使用领取时的代码；新实例使用当前发布版本。回退可在版本历史重新发布旧包。</p></div></section><section ${tab==='routes'?'':'hidden'}>${routeTable(active,d.routes||[],d.reference_routes||[])}</section><section ${tab==='import'?'':'hidden'}><div class="r2-import"><label>导入适配包 JSON<input type="file" accept=".json" data-import></label><small>导入只登记，点击“发布此版本”才生效。最多 2 MB。</small></div><div class="r2-group"><p>适配包包含在客户端执行的 Python 代码。只上传你审查过的包，不放 Key、config.json 或其他私密文件。</p><p class="help">包内需要包含全部当前使用的服务商。需要新运行库或新协议的适配器仍需升级客户端。</p></div></section><section ${tab==='history'?'':'hidden'}>${cards||'<p class="muted">暂无导入记录。</p>'}</section></div><div class="r2-footer"><p data-adapter-message role="status">${esc(note)}</p><button type="button" data-refresh>刷新</button></div>`;
  dialog.querySelector('[data-close]').onclick=()=>dialog.close();
  dialog.querySelector('[data-refresh]').onclick=()=>render().catch(error);
  const refForm=dialog.querySelector('[data-ref-form]');
  if(refForm){
   function showPolicy(){
    const [app,provider]=refForm.elements.route.value.split('/');
    const model=refForm.elements.model.value.trim();
    const selected=d.reference_routes.find(r=>r.application===app&&r.provider===provider&&r.model===model);
    refForm.elements.mode.value=selected?.mode||'auto';
   }
   refForm.elements.route.onchange=showPolicy;
   refForm.elements.model.oninput=showPolicy;
   refForm.onsubmit=async e=>{
    e.preventDefault();
    const [application,provider]=refForm.elements.route.value.split('/');
    const submit=refForm.querySelector('button');submit.disabled=true;
    try{
     await api('adapters/reference-route',{application,provider,model:refForm.elements.model.value.trim(),mode:refForm.elements.mode.value,sha256:d.active});
     await render('参考图线路已保存，请在客户端刷新后台配置。');
    }catch(e){error(e);}finally{submit.disabled=false;}
   };
  }
  dialog.querySelectorAll('[data-route]').forEach(select=>select.onchange=async()=>{
   const previous=select.querySelector('option[selected]').value;
   select.disabled=true;
   try{
    await api('adapters/route',{provider:select.dataset.route,application:select.dataset.app,mode:select.value,sha256:d.active});
    await render('线路已保存，客户端刷新配置后生效。');
   }catch(e){select.value=previous;error(e);}finally{select.disabled=false;}
  });
  dialog.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>{tab=b.dataset.tab;render().catch(error);});
  dialog.querySelector('[data-import]').onchange=async e=>{const f=e.target.files[0];if(!f)return;e.target.disabled=true;try{if(f.size>2097152)throw Error('适配包最多 2 MB');const bundle=JSON.parse(await f.text());const r=await api('adapters/import',{bundle});tab='history';await render(`已导入 ${r.version}，尚未发布。`);}catch(e){error(e);}finally{e.target.disabled=false;e.target.value='';}};
  dialog.querySelectorAll('[data-publish]').forEach(b=>b.onclick=async()=>{b.disabled=true;try{await api('adapters/publish',{sha256:b.dataset.publish});tab='current';await render('已发布。客户端登录或刷新后台配置后获取。');}catch(e){error(e);}finally{b.disabled=false;}});
  if(!dialog.open)dialog.showModal();
 }
 dialog.addEventListener('close',()=>dialog.replaceChildren());
 button.onclick=()=>safe(()=>render());
})();
