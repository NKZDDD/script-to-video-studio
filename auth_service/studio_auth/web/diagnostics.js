'use strict';
(() => {
 const dialog=document.createElement('dialog');dialog.id='request-diagnostics';
 dialog.innerHTML=`<div class="dialog-title"><h2 id="diagnostics-title">请求诊断</h2><button id="diagnostics-close">关闭</button></div>
 <p class="help">输入客户端日志中的转发任务编号，可查看服务器向服务商上传参考图、提交生成、查询和下载的记录。按适配器实际执行的阶段显示。直连任务可查看客户端上报。</p>
 <form id="diagnostics-filter" class="toolbar">
 <label>来源<select name="source"><option value="">全部</option><option value="server">服务端收到</option><option value="relay">服务器转发到上游</option><option value="client">客户端上报</option></select></label>
 <label>类型<select name="kind"><option value="">全部</option><option value="auth">登录服务</option><option value="llm">LLM 调用</option><option value="provider">生产任务</option><option value="local">本地操作</option></select></label>
 <label>结果<select name="outcome"><option value="">全部</option><option value="error">异常（含待确认）</option><option value="success">成功</option></select></label>
 <label>收到时间<select name="hours"><option value="24">24 小时内</option><option value="168">7 天内</option><option value="720">30 天内</option></select></label>
 <label>登录请求编号<input name="request_id" maxlength="36" placeholder="登录服务 UUID"></label>
 <label>服务商请求编号<input name="upstream_request_id" maxlength="128" placeholder="截图中的 request id"></label>
 <label>转发任务 / 用量编号<input name="usage_event_id" maxlength="36" placeholder="客户端任务编号或用量 event_id"></label><button>查询 / 刷新</button></form>
 <p id="diagnostics-message" role="status"></p><div class="table-wrap"><table><thead><tr><th>发生 / 收到时间</th><th>来源 / 操作</th><th>耗时 / 结果</th><th>错误类型</th><th>设备 / 版本 / 目标</th><th>请求编号</th></tr></thead><tbody id="diagnostics-rows"></tbody></table></div>
 <div class="pager"><span id="diagnostics-count"></span><button id="diagnostics-prev">上一页</button><button id="diagnostics-next">下一页</button><button id="diagnostics-export">导出当前页 JSON</button></div>
 <p class="help">登录请求可用相同编号对照客户端总耗时和服务端处理耗时；差值还包含代理、传输及客户端处理，不能据此单独认定哪方网络故障。LLM、生产任务耗时包含等待、轮询和重试，并非单次 HTTP 耗时。本地操作耗时包含磁盘读写，不代表网络耗时。</p>
 <p class="help">此页用于查询近期诊断。超过 30 天或全站 50,000 条的记录，归档校验成功后可在「任务中心 → 永久日志归档」下载。登录失败显示的账号可能只是请求方填写的名称。诊断不记录密码、Key、提示词、请求正文或素材路径。</p>`;
 document.body.append(dialog);
 const q=s=>dialog.querySelector(s),form=q('#diagnostics-filter');
 let account='',page=1,total=0,generation=0,exportData=null;
 const labels={auth:'登录服务',llm:'LLM 调用',provider:'生产任务',local:'本地操作',
   none:'—',dns:'DNS 解析失败',tls:'TLS / 证书错误',timeout:'超时',connection:'连接失败',http:'HTTP 错误',
   authentication:'认证拒绝',validation:'响应或参数格式异常',cancelled:'已取消',unknown:'未分类错误'};
 const stages={authorize:'授权检查',references:'参考图处理 / 上传',submit:'提交生成',query:'查询结果',request:'接口请求',download:'下载结果',complete:'完成'};
 const authLabels={login:'账号登录',verify:'验证会话',refresh:'续期',logout:'退出登录',adapters:'拉取适配包',
   ...(typeof revocationReasons==='undefined'?{}:revocationReasons),
   login_page:'显示登录页',page_restored:'恢复工作台',session_cleared:'清除本地会话',
   access_expired:'访问凭证已到续期时间',invalid_session:'会话无效',invalid_credentials:'账号或密码错误',
   application_removed:'应用权限已收回',application_not_granted:'未开通当前应用',application_mismatch:'会话所属应用不匹配',session_revoked:'服务端会话已撤销',session_expired:'服务端会话已到期',session_not_found:'凭证未匹配到会话',
   device_mismatch:'设备标识不匹配',refresh_reused:'续期凭证已被使用',refresh_failed:'续期失败',
   verify_rejected:'验证被拒绝',auth_unavailable:'登录服务通信异常',auth_response_invalid:'登录响应格式异常',
   client_restarted:'本地程序已重新启动',local_session_missing:'本地会话已失效',login_required:'需要登录',
   local_status_unreachable:'无法读取本地登录状态',workspace_load_failed:'本地工作台加载失败',
   manual_logout:'用户主动退出',new_login:'用户发起新的登录',login_setup_failed:'登录初始化失败',
   account_expired:'账号已到期',account_disabled:'账号已停用',device_limit:'设备名额已满',
   auth_busy:'登录服务繁忙',rate_limited:'请求过于频繁',configuration_invalid:'账号配置加载失败',
   client_unregistered:'构建未登记',update_required:'需要升级客户端',other_error:'其他错误'};
 function operationLabel(e){
   if(e.kind==='auth')return String(e.operation).split('.').map(v=>Object.hasOwn(authLabels,v)?authLabels[v]:v).join(' · ');
   return stages[e.operation]||e.operation;
 }
 const hints={proxy_connection:'代理连接中断',model_missing:'服务商未读到模型参数',single_reference_only:'此通道只接受 1 张参考图，未开启 Blend',r2_unauthorized:'账号未获 R2 上传授权',r2_unavailable:'R2 上传配置不可用',bad_gateway:'网关返回 502；需核对是否已创建任务'};
 const results={not_submitted:'未进入生成提交',attempted:'已尝试提交',submitted:'已提交',completed:'完成',failed:'明确失败',pending:'待取回',unknown:'结果待确认'};
 const timingLabels={session_wait:'等待会话校验',session_check:'在线会话与版本校验',adapter_load:'加载适配包',update_wait:'等待更新互斥锁',submitted_scan:'扫描原任务编号',materials:'材料与版本',references:'音视频引用',outputs_scan:'产物目录扫描',outputs_validate:'产物内容校验',history:'历史批次',capabilities:'模型能力',configuration:'项目配置',consistency:'读取一致性检查',assemble_response:'响应组装',lock_wait:'锁等待',json_encode:'JSON 编码',response_write:'响应发送',tasks:'任务数',files_read:'实际文件读取',cache_hits:'文件缓存命中',directories_scanned:'目录扫描',outputs_checked:'产物重新校验',outputs_reused:'产物校验复用',snapshot_hit:'快照命中',refresh_retries:'并发变化重试'};
 const localReasons={input_changed:'读取期间项目文件发生变化',output_changed:'校验期间产物发生变化',publication_changed:'读取期间材料版本切换',file_missing:'项目目录或必要文件找不到',access_denied:'文件访问被拒绝',invalid_json:'JSON 文件格式无效',invalid_text:'文本编码无效',io_timeout:'文件读取超时',io_error:'文件读写错误',validation_error:'项目数据校验失败',unexpected_error:'未预期的本地错误'};
 function timing(e){if(!e.timing)return '';const f=e.timing.failure;
   const failure=f?`<div>${e.outcome==='success'?'重试前原因':'本地读取原因'}：${esc(localReasons[f.reason]||'未分类')}；阶段：${esc(timingLabels[f.stage]||'未采集')}${['errno','winerror'].filter(k=>Number.isInteger(f[k])&&f[k]>=0&&f[k]<=65535).map(k=>`；${k}=${f[k]}`).join('')}</div>`:'';
   return failure+'<details><summary>分阶段耗时 / 文件访问</summary>'+Object.entries(e.timing.stages_ms||{}).map(([k,v])=>`<div>${esc(timingLabels[k]||k)}：${(v/1000).toFixed(3)} 秒</div>`).join('')+Object.entries(e.timing.counts||{}).map(([k,v])=>`<div>${esc(timingLabels[k]||k)}：${esc(v)}</div>`).join('')+'<small>后台刷新与页面请求分别记录；阶段不包含服务商生成耗时。</small></details>';}
 globalThis.studioLocalTiming=timing;
 function production(e){const p=e.production;if(!p)return '';
   if(e.source==='relay')return `<details><summary>转发详情 · ${esc(stages[p.stage]||p.stage)} · ${esc(p.model)}</summary>
    <div>${p.application==='batch'?'批量创作':'Studio'} · ${esc(p.key_name||p.provider)} · ${p.scope==='adapter'?'适配器处理异常':'HTTP 调用 '+esc(p.attempts)+' 次'}</div>
    <div>转发任务 / 用量编号：${esc(p.usage_event_id)}</div></details>`;
   return `<details><summary>任务详情 · ${esc(p.key_name||p.provider)} · ${esc(p.model)}</summary>
   <div>批量版 · 批次 ${esc(p.batch_id)} · 第 ${esc(p.task_index)} 条 · 尝试 ${esc(p.attempt)}</div>
   <div>阶段：${esc(stages[p.stage]||p.stage)} · 当时上报：${esc(results[p.result_state]||p.result_state)}</div>
   ${e.usage_status ? `<div>当前用量结果：${esc(results[e.usage_status]||e.usage_status)}</div>` : ''}
   <div>参考图 ${esc(p.reference_count)} 张；请求发起时联网方式：${esc({system:'跟随系统代理',direct:'直连',custom:'指定代理',unknown:'未采集'}[p.network_mode]||p.network_mode)}</div>
   <div>请求模型：${esc(p.wire_model||'未采集')}；Key ID：${esc(p.key_id||'—')}</div>
   <div>服务商任务：${esc(p.task_id||'未取得')}；用量编号：${esc(p.usage_event_id||'未进入用量计数')}</div>
   <div>适配包校验码：${esc(p.adapter_hash||'未提供')}</div></details>`;
 }
 async function refresh(){
   const ticket=++generation,params=new URLSearchParams(new FormData(form));params.set('page',String(page));
   if(adminApplication)params.set('application',adminApplication);
   exportData=null;q('#diagnostics-message').textContent='正在读取记录…';
   try{const d=await api('users/'+encodeURIComponent(account)+'/diagnostics?'+params);
     if(ticket!==generation||!dialog.open)return;
     total=d.total;exportData={account,page,filters:Object.fromEntries(params),...d};
     q('#diagnostics-message').textContent=d.server_recording_error?'服务端诊断写入异常，部分记录可能缺失。':d.server_dropped_since_start?`本次服务运行期间有 ${d.server_dropped_since_start} 条诊断未保存（队列满或存储异常）。`:'';
     q('#diagnostics-rows').innerHTML=d.events.map(e=>`<tr><td>${esc(date(e.at))}<br><small>收到：${esc(date(e.received_at))}</small></td>
       <td>${e.source==='relay'?'服务器转发到上游':e.source==='server'?'服务端收到':'客户端上报'}<br>${esc(labels[e.kind])} · ${esc(operationLabel(e))}${e.auth_reason?'<br>'+esc(authLabels[e.auth_reason]||e.auth_reason):''}${e.identity==='claimed'?'<br><small>账号名称未经认证</small>':''}${e.production?'<br>'+esc(e.production.key_name||e.production.provider)+' · '+esc(e.production.model):''}</td>
       <td>${(e.duration_ms/1000).toFixed(3)} 秒<br>${esc(results[e.production?.result_state]||(e.outcome==='error'?'失败':'成功'))}${e.status?' · HTTP '+esc(e.status):''}${timing(e)}</td>
       <td>${esc(labels[e.category]||e.category)}${e.production?.error_hint?'<br>'+esc(hints[e.production.error_hint]||e.production.error_hint):''}${e.client_recording_error?'<br>客户端暂存异常':''}${e.client_dropped_since_start?'<br>客户端诊断缺失 '+esc(e.client_dropped_since_start)+' 条':''}</td><td>${esc(e.device||'—')}<br>${esc(e.version||'版本未提供')}<br>${esc(e.host||e.peer||'—')}</td>
       <td>${e.production?.upstream_request_id?'服务商：'+esc(e.production.upstream_request_id)+'<br>':''}${esc(e.request_id||'—')}</td></tr>${e.production?'<tr class="production-detail"><td colspan="6">'+production(e)+'</td></tr>':''}`).join('')||'<tr><td colspan="6">暂无匹配记录。客户端诊断需要升级客户端；断网期间不会实时到达后台。</td></tr>';
     q('#diagnostics-count').textContent=`共 ${total} 条，第 ${page} / ${Math.max(1,Math.ceil(total/50))} 页`;
     q('#diagnostics-prev').disabled=page<=1;q('#diagnostics-next').disabled=page*50>=total;
   }catch(e){if(ticket===generation)q('#diagnostics-message').textContent=e.message;}
 }
 form.onsubmit=e=>{e.preventDefault();page=1;refresh();};
 q('#diagnostics-close').onclick=()=>dialog.close();dialog.onclose=()=>{generation++;exportData=null;q('#diagnostics-rows').replaceChildren();};
 q('#diagnostics-export').onclick=()=>{if(!exportData)return;const url=URL.createObjectURL(new Blob([JSON.stringify(exportData,null,2)],{type:'application/json'}));
   const a=document.createElement('a');a.href=url;a.download=`production-diagnostics-page-${exportData.page}.json`;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);};
 q('#diagnostics-prev').onclick=()=>{page--;refresh();};q('#diagnostics-next').onclick=()=>{page++;refresh();};
 document.querySelector('#users').addEventListener('click',e=>{
   const b=e.target.closest('[data-action="diagnostics"]');if(!b)return;e.stopImmediatePropagation();
   account=rows[Number(b.dataset.index)].username;page=1;form.reset();
   q('#diagnostics-title').textContent='请求诊断 · '+account+(adminApplication?' · '+appNames[adminApplication]:'');dialog.showModal();refresh();
 },true);
})();
