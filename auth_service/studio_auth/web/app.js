'use strict';
// Native dialogs report backdrop clicks on the dialog itself. Keep clicks in
// its padding, and drags that start inside it, from discarding an edit.
function installDialogDismiss(root){
 let pressed=null;
 const outside=e=>{
  const d=e.target;
  if(d?.tagName!=='DIALOG'||!d.open)return null;
  const r=d.getBoundingClientRect();
  return e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom?d:null;
 };
 root.addEventListener('pointerdown',e=>{pressed=e.button===0?outside(e):null;});
 root.addEventListener('pointercancel',()=>{pressed=null;});
 root.addEventListener('click',e=>{const d=outside(e);if(d&&d===pressed)d.close();pressed=null;});
}
const $=s=>document.querySelector(s);
let authEpoch=0,csrf='',accountCsrf='',page=1,rows=[],editing=null,total=0;
const appNames={studio:'Respect Studio',batch:'批量创作'};
let adminApplication='', userListRequest=0;
function renderAdminApplication() {
 for(const button of $('#admin-apps').querySelectorAll('[data-app]')){
   button.setAttribute('aria-pressed',String(button.dataset.app===adminApplication));
 }
 $('#accounts-title').textContent=adminApplication ? appNames[adminApplication]+'账号' : '账号管理';
 $('#open-tasks').hidden=adminApplication==='studio';
}
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const date=v=>v==null?'永久有效':new Date(v*1000).toLocaleString();
const revocationReasons={same_device_login:'同一设备重新登录',manual_logout:'主动退出',refresh_reused:'续期凭证重复使用',
 password_reset:'密码已重置',device_limit_updated:'设备名额已调整',admin_revoked:'管理员撤销',
 application_removed:'应用权限已收回',account_disabled:'账号已停用',team_disabled:'主账号停用子账号'};
function sessionState(s,now){
 if(s.revoked_at==null)return s.expires_at<=now?'已过期':'有效';
 const reason=revocationReasons[s.reason]||'';
 return '已撤销 · '+date(s.revoked_at)+(reason?' · '+reason:'');
}
function message(text,error=false){$('#message').textContent=text;$('#message').classList.toggle('error',error);$('#message').hidden=!text;}
function locked(){authEpoch++;csrf='';accountCsrf='';clearTeam();adminApplication='';userListRequest++;rows=[];$('#users').replaceChildren();document.querySelectorAll('dialog[open]').forEach(d=>d.close());$('#login').hidden=false;$('#workspace').hidden=true;$('#identity').hidden=true;$('#editor').close();document.querySelector('#provisioning')?.close();document.querySelector('#r2-manager')?.close();document.querySelector('#adapter-manager')?.close();document.querySelector('#request-diagnostics')?.close();window.dispatchEvent(new Event('studio-admin-auth'));}
async function api(path,body){
 const epoch=authEpoch;
 const response=await fetch('/admin/api/'+path,body===undefined?{cache:'no-store'}:{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf||accountCsrf},body:JSON.stringify(body)});
 let data;try{data=await response.json();}catch{throw Error(response.status===413?'上传被拒绝（HTTP 413）：请将本站反向代理 location 中的 client_max_body_size 改为 3m，保存并重载 Nginx 后重试。':`服务返回了无法解析的响应（HTTP ${response.status}），请检查反向代理和服务状态。`);}
 if(epoch!==authEpoch)throw Error('登录状态已变更，请刷新。');
 if(!response.ok){if((response.status===401&&path!=='login')||['account_disabled','account_expired'].includes(data.error?.code))locked();throw Object.assign(Error(data.error?.message||'操作失败，请重试'),{code:data.error?.code});}return data;
}
async function authorized(data){
 authEpoch++;
 const admin=data.role==='admin';
 csrf=admin?data.csrf_token:'';
 accountCsrf=admin?'':data.csrf_token;
 $('#admin-name').textContent=data.username;
 $('#login').hidden=true;
 $('#workspace').hidden=!admin;
 $('#identity').hidden=false;
 $('#login-form').reset();
 clearTeam();
 $('#team-workspace').hidden=admin;
 message('');
 window.dispatchEvent(new Event('studio-admin-auth'));
 if(admin){adminApplication='';page=1;renderAdminApplication();await load();}else{renderTeamApplications(data.applications);await loadTeam();}
}
async function load(){
 const ticket=++userListRequest;
 const params=new URLSearchParams({q:$('#query').value.trim(),page:String(page)});
 if(adminApplication)params.set('application',adminApplication);
 const d=await api('users?'+params);
 if(ticket!==userListRequest||!csrf)return;
 rows=d.users;total=d.total;$('#count').textContent=`共 ${total} 个账号`;
 $('#users').innerHTML=rows.map((u,i)=>{const expired=u.expires_at!==null&&u.expires_at<=d.server_time,status=!u.enabled?'已停用':expired?'已到期':'正常';return `<tr><td>${esc(u.username)}${u.owner?'<br><small class="muted">主账号 '+esc(u.owner)+'</small>':''}</td><td>${u.applications.map(a=>esc(appNames[a])).join('、')}</td><td><span class="badge ${status==='正常'?'':'bad'}">${status}</span></td><td>${esc(date(u.expires_at))}</td><td>${u.max_devices||'不限'}</td><td>${[['edit','编辑'],['owner','子账号归属'],['quota','次数额度'],['toggle',u.enabled?'停用':'启用'],['password','重置密码'],['sessions','登录设备'],['revoke','撤销登录'],['providers','分配 Key'],['storage','R2 授权'],['usage','用量对账'],['client-reports','客户端日志'],['diagnostics','请求诊断']].map(([action,label])=>`<button data-action="${action}" data-index="${i}">${label}</button>`).join('')}</td></tr>`;}).join('')||'<tr><td colspan="6" class="muted">没有匹配的账号，点击“创建账号”开始。</td></tr>';
 $('#page-label').textContent=`第 ${page} 页 / 共 ${Math.max(1,Math.ceil(total/50))} 页`;$('#prev').disabled=page<=1;$('#next').disabled=page*50>=total;
}
async function safe(fn){try{await fn();}catch(e){message(e.message,true);}}
installDialogDismiss(document);
$('#login-form').addEventListener('submit',e=>{e.preventDefault();safe(async()=>{const b=e.target.querySelector('button');b.disabled=true;try{const f=new FormData(e.target);await authorized(await api('login',{username:f.get('username').trim(),password:f.get('password')}));}finally{b.disabled=false;e.target.elements.password.value='';}});});
$('#admin-apps').onclick=event=>{
 const button=event.target.closest('[data-app]');
 if(!button||!csrf||button.dataset.app===adminApplication)return;
 adminApplication=button.dataset.app;
 page=1;rows=[];$('#users').replaceChildren();$('#count').textContent='';
 renderAdminApplication();safe(load);
};
$('#logout').onclick=()=>safe(async()=>{await api('logout',{});locked();location.replace('/admin/');});
$('#search-form').onsubmit=e=>{e.preventDefault();page=1;safe(load);};$('#refresh').onclick=()=>safe(load);
$('#prev').onclick=()=>{page--;safe(load);};$('#next').onclick=()=>{page++;safe(load);};
function localTime(ts){if(ts==null)return '';const d=new Date(ts*1000);return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16);}
function open(mode,user){editing={mode,user};$('#editor-title').textContent=mode==='create'?'创建账号':mode==='password'?'重置密码 · '+user.username:'编辑账号 · '+user.username;$('#editor-error').textContent='';$('#session-list').hidden=true;$('#editor-form').hidden=false;
 let html=mode==='create'?'<label>账号<input name="username" required minlength="3" maxlength="64" pattern="[a-zA-Z0-9][a-zA-Z0-9_.@+\\-]{2,63}" autocomplete="off"></label>':'';
 if(mode==='create'||mode==='password')html+='<label>新密码<input name="password" type="password" required minlength="12" maxlength="128" autocomplete="new-password"></label><label>再次输入密码<input name="confirm" type="password" required minlength="12" maxlength="128" autocomplete="new-password"></label><p class="help">至少 12 个字符。重置密码会撤销该账号全部旧登录。</p>';
 if(mode!=='password')html+=`<label>到期时间（当前电脑时区）<input name="expires" type="datetime-local" value="${localTime(user?.expires_at)}"></label><p class="help">留空表示永久有效。</p><label>设备数量上限<input name="max_devices" type="number" min="0" max="100000" step="1" required value="${user?.max_devices||0}"></label><p class="help">0 表示不限；修改设备上限会撤销该账号全部旧登录。</p>`;
 if(mode!=='password'){
   const selected=user?.applications || (adminApplication?[adminApplication]:[]);
   const choices=Object.entries(appNames).map(([id,label])=>
     `<label><input type="checkbox" name="applications" value="${id}" ${selected.includes(id)?'checked':''}>${label}</label>`);
   html+='<fieldset class="app-grants"><legend>可登录应用</legend>'+choices.join('')+'</fieldset>';
 }
 $('#fields').innerHTML=html;$('#editor').showModal();$('#fields input')?.focus();
}
$('#create').onclick=()=>open('create');$('#close').onclick=$('#cancel').onclick=()=>$('#editor').close();
$('#editor').addEventListener('close',()=>{$('#fields').replaceChildren();editing=null;});
$('#editor-form').onsubmit=async e=>{e.preventDefault();const b=$('#save');b.disabled=true;$('#editor-error').textContent='';try{const f=new FormData(e.target),{mode,user}=editing,body={};if(mode==='create'||mode==='password'){if(f.get('password')!==f.get('confirm'))throw Error('两次密码不一致');body.password=f.get('password');}if(mode!=='password'){
 const apps=f.getAll('applications');
 if(!apps.length)throw Error('请至少开通一个应用');
 if(mode==='create'||apps.join()!==user.applications.join())body.applications=apps;
 body.expires_at=f.get('expires')?Math.floor(new Date(f.get('expires')).getTime()/1000):null;const limit=Number(f.get('max_devices'));if(mode==='create'||limit!==user.max_devices)body.max_devices=limit;}if(mode==='create')body.username=f.get('username').trim();
 await api(mode==='create'?'users':'users/'+encodeURIComponent(user.username)+(mode==='password'?'/password':'/settings'),body);$('#editor').close();message('已保存');if(mode==='create'){page=1;$('#query').value='';}await load();}catch(e){$('#editor-error').textContent=e.message;}finally{b.disabled=false;}};
$('#users').onclick=e=>{const button=e.target.closest('[data-action]');if(!button)return;const user=rows[Number(button.dataset.index)],action=button.dataset.action;if(!['edit','password','sessions','toggle','revoke'].includes(action))return;if(action==='edit'||action==='password'){open(action,user);return;}
 safe(async()=>{button.disabled=true;try{const url='users/'+encodeURIComponent(user.username);if(action==='sessions'){const d=await api(url+'/sessions'+(adminApplication?'?application='+adminApplication:''));$('#editor-title').textContent='登录设备 · '+user.username;$('#editor-form').hidden=true;$('#session-list').hidden=false;$('#session-list').innerHTML='<p class="help">显示最近 100 条登录记录；未过期且未撤销的登录占用设备名额。</p><table><thead><tr><th>应用</th><th>设备</th><th>登录时间</th><th>状态</th></tr></thead><tbody>'+d.sessions.map(s=>`<tr><td>${esc(appNames[s.application]||'历史记录')}</td><td>${esc(s.device_name)}</td><td>${esc(date(s.created_at))}</td><td>${esc(sessionState(s,d.server_time))}</td></tr>`).join('')+'</tbody></table>';if(!d.sessions.length)$('#session-list').innerHTML='<p class="muted">暂无登录设备。</p>';$('#editor').showModal();return;}
 if(!confirm(action==='revoke'?`撤销 ${user.username} 的全部登录？客户端需要重新登录。`:`确认${user.enabled?'停用':'启用'} ${user.username}？`))return;
 await api(url+(action==='revoke'?'/revoke':'/settings'),action==='revoke'?{}:{enabled:!user.enabled});message('操作已生效');await load();}finally{button.disabled=false;}});
};
safe(async()=>{try{await authorized(await api('me'));}catch(e){locked();if(e.message!=='请先登录管理后台')message(e.message,true);}});
