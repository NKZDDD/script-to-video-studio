'use strict';
(() => {
  const button=document.createElement('button');
  button.id='reconciliation-open';
  button.textContent='异常对账';
  $('#billing-prices').before(button);
  const panel=document.createElement('dialog');
  panel.id='reconciliation';
  panel.setAttribute('aria-labelledby','rec-title');
  panel.innerHTML=`
    <div class="rec-heading"><div><h2 id="rec-title">异常对账</h2>
    <span class="muted">复核标记仅供管理员跟进，不更改扣款、次数或登录权限。</span></div>
    <button id="rec-close">关闭</button></div>
    <div class="rec-line"><button data-mode="cases" aria-pressed="true">异常记录</button>
      <button data-mode="direct" aria-pressed="false">直连账单比对</button>
      <label>最近 <select id="rec-days"><option value="1">24 小时</option><option value="7" selected>7 天</option>
      <option value="30">30 天</option><option value="90">90 天</option></select></label>
    </div>
    <form id="rec-form" class="rec-line">
      <select aria-label="应用" name="application"><option value="">全部应用</option><option value="studio">Studio</option><option value="batch">批量创作</option></select>
      <input name="search" placeholder="账号、用量编号、任务号、模型" maxlength="200" aria-label="搜索异常">
      <select aria-label="异常类型" name="category"><option value="">全部异常</option></select>
      <select aria-label="复核状态" name="review"><option value="">全部复核状态</option></select>
      <label>等待超过 <select name="hours"><option value="1">1 小时</option><option value="6">6 小时</option><option value="24" selected>24 小时</option><option value="48">48 小时</option></select></label>
      <button class="primary">查询 / 刷新</button>
    </form>
    <section id="rec-direct" hidden>
      <p>仅核对有任务号的后台分配直连任务，覆盖同一把 Key 的所有账号和应用。按系统收到用量的时间取数。请确认上游账单范围一致，排除退款、赠送、测试及转发任务。</p>
      <div class="rec-line"><select id="rec-scope" aria-label="直连服务商和 Key"></select>
        <label>上游已结算单号 <input type="file" accept=".csv,.txt" id="rec-file"></label>
        <button id="rec-compare" class="primary">比对任务号</button></div>
      <p class="muted">请选择 UTF-8 单列 CSV 或文本，每行一个任务 ID，最多 10,000 行。文件仅在当前浏览器内处理。上游缺号时需核对账单范围和共用 Key。</p>
    </section>
    <div id="rec-status" role="status"></div>
    <div id="rec-counts"></div>
    <div class="rec-scroll"><table><thead id="rec-head"></thead><tbody id="rec-body"></tbody></table></div>
    <div class="rec-line rec-foot"><span id="rec-total"></span><button id="rec-prev">上一页</button>
      <button id="rec-next">下一页</button><button id="rec-save">导出本页 JSON</button></div>
    <p class="muted">登录版本与构建由客户端上报。缺失、未登记、待补报或仅统计都需要复核。已完成原任务的取回不重复计数。可复制用量编号到账号的「用量对账」「余额与消费」核实，再查「请求诊断」。</p>`;
  document.body.append(panel);
  const q=s=>panel.querySelector(s), form=q('#rec-form');
  const names={held:'预留中',completed:'成功',failed:'失败',pending:'待取回',unknown:'待确认',
    attempted:'已申请',submitted:'已提交',ready:'已就绪',running:'执行中',upload:'上传中'};
  const builds={mismatch:'构建不匹配',unregistered:'构建未登记',unknown:'信息缺失',required:'低于最低版本'};
  const label=x=>names[x]||x||'—';
  const id=x=>'<code>'+esc(x||'—')+'</code>';
  let mode='cases',generation=0,page=1,visible=[],direct=[],groups=[],filters='',day=7;
  const live=t=>generation===t&&panel.open&&csrf;
  const notice=v=>{q('#rec-status').textContent=v};
  function clear(){
    generation++;visible=[];direct=[];page=1;
    for(const sel of ['#rec-head','#rec-body','#rec-total','#rec-counts'])q(sel).replaceChildren();
    for(const sel of ['#rec-prev','#rec-next','#rec-save'])q(sel).disabled=true;
    notice('');
  }
  function show(headers,rows,total){
    q('#rec-head').innerHTML='<tr>'+headers.map(h=>'<th>'+esc(h)+'</th>').join('')+'</tr>';
    q('#rec-body').innerHTML=rows.length?rows.map(cells=>'<tr>'+cells.map(c=>'<td>'+c+'</td>').join('')+'</tr>').join(''):
      '<tr><td colspan="'+headers.length+'">当前条件下没有记录</td></tr>';
    q('#rec-total').textContent='共 '+total+' 条 · 第 '+page+' / '+Math.max(1,Math.ceil(total/50))+' 页';
    q('#rec-prev').disabled=page===1;q('#rec-next').disabled=page*50>=total;q('#rec-save').disabled=!rows.length;
    q('.rec-scroll').scrollTop=0;
  }
  async function listing(n=1){
    const ticket=++generation;
    if(n===1)filters=new URLSearchParams(new FormData(form)).toString();
    notice('正在核对…');
    try{
      const d=await api('reconciliation?'+filters+'&page='+n+'&days='+day);
      if(!live(ticket))return;
      for(const [field,values] of [['category',d.categories],['review',d.reviews]]){
        const s=form.elements[field];
        if(s.options.length===1)for(const [value,name] of Object.entries(values))s.add(new Option(name,value));
      }
      page=n;visible=d.items;
      q('#rec-counts').innerHTML=Object.entries(d.counts).map(([k,v])=>'<span>'+esc(d.categories[k])+' <b>'+v+'</b></span>').join('');
      notice('截至 '+date(d.now)+' · 一笔可有多种异常。证据变化后重新复核。无时间记录的旧版次数预留单列，始终可见。');
      show(['最近时间 / 账号','异常线索','订单或设备','状态与扣款','复核'],d.items.map((r,i)=>{
        const state=r.build?esc(builds[r.build]||r.build):
          '用量 '+esc(label(r.usage))+' · 次数 '+esc(label(r.quota))+'<br>金额 '+
          (r.funded===0?'仅统计':r.money==='failed'?'已释放':r.money==='completed'?'已结算':esc(label(r.money)))+
          (r.funded&&r.charged!=null?' ¥'+(r.charged/10000).toFixed(4):'')+(r.relay?'<br>转发 '+esc(label(r.relay)):'')+
          (r.rate!=null&&r.units?'<br>锁定 ¥'+(r.rate/10000).toFixed(4)+' × '+Number(r.units)+(r.kind==='video'?' 秒':' 张'):'')+
          (r.kind==='video'&&r.actual_ms>0?'<br>成片 '+Number(r.actual_ms)/1000+' 秒':'');
        const details=r.build?esc(r.device)+'<br>'+esc(r.version||'版本未上报'):
          '<b>'+esc(r.provider)+' · '+esc(r.model)+'</b><br>用量 '+id(r.event_id)+'<br>任务 '+id(r.task_id)+(r.key_id?'<br>Key 标识 '+id(r.key_id):'');
        return [(r.at?esc(date(r.at)):'时间未知')+'<br><b>'+esc(r.account)+'</b> · '+esc(appNames[r.app]||'未知应用'),
          r.codes.map(k=>'<span class="rec-flag">'+esc(d.categories[k])+'</span>').join(' '),details,state,
          '<select data-idx="'+i+'" aria-label="标记复核结果">'+Object.entries(d.reviews).map(([v,t])=>'<option value="'+v+'" '+(v===r.review?'selected':'')+'>'+esc(t)+'</option>').join('')+'</select>'+
          (r.actor?'<small>'+esc(r.actor)+' · '+esc(date(r.reviewed_at))+'</small>':'')];
      }),d.total);
    }catch(e){if(live(ticket)){clear();notice(e.message)}}
  }
  q('#rec-body').onchange=async e=>{
    const el=e.target;
    if(el.dataset.idx===undefined)return;
    const r=visible[+el.dataset.idx],ticket=generation;
    el.disabled=true;
    try{
      await api('reconciliation/review',{case_id:r.case_id,revision:r.revision,status:el.value});
      if(live(ticket))await listing(page);
    }catch(err){if(live(ticket)){el.disabled=false;el.value=r.review;notice(err.message)}}
  };
  async function switchMode(next){
    clear();mode=next;day=+q('#rec-days').value;
    panel.dataset.mode=next;
    panel.querySelectorAll('[data-mode]').forEach(el=>el.setAttribute('aria-pressed',String(el.dataset.mode===next)));
    q('#rec-direct').hidden=mode!=='direct';form.hidden=mode!=='cases';
    q('#rec-file').value='';q('#rec-scope').replaceChildren();groups=[];
    if(mode==='cases')return listing();
    const ticket=generation;
    notice('正在读取直连任务范围…');
    try{
      const d=await api('reconciliation/direct?days='+day);
      if(!live(ticket))return;
      groups=d.groups;
      groups.forEach((g,i)=>q('#rec-scope').add(new Option(g.provider+' · '+(g.name?g.name+' · ':'')+g.key_id+' ('+g.n+' 笔)',String(i))));
      notice(groups.length?'':'时段内暂无可按任务号比对的直连数据。');
    }catch(e){if(live(ticket))notice(e.message)}
  }
  function showDirect(n){
    page=n;visible=direct.slice((n-1)*50,n*50);
    show(['比对结果','服务商任务 ID','上游已结算','账号 / 应用','用量编号 / 用量状态 / 金额状态'],visible.map(r=>[
      '<span class="'+(r.result.startsWith('相符')?'rec-match':'rec-flag')+'">'+esc(r.result)+'</span>',
      id(r.task),r.paid?'是':'未列出',r.events.map(e=>esc(e.username)+' · '+esc(appNames[e.app])).join('<br>')||'无法归属',
      r.events.map(e=>id(e.event_id)+'<br>用量 '+esc(label(e.status))+' · 金额 '+
        esc(e.funded===0?'仅统计':e.money==='failed'?'已释放':e.money==='completed'?'已结算':label(e.money))+
        (e.funded&&e.charged!=null?' ¥'+(e.charged/10000).toFixed(4):'')).join('<br>')||'—'
    ]),direct.length);
  }
  q('#rec-compare').onclick=async()=>{
    clear();
    const group=groups[q('#rec-scope').selectedIndex],file=q('#rec-file').files[0],ticket=generation;
    if(!group||!file||file.size>4000000)return notice('请确认 Key 并选择不超过 4 MB 的任务号清单。');
    try{
      const text=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
      if(!live(ticket))return;
      const rows=text.split(/\r?\n/).map(l=>l.trim().replace(/^"([^"]+)"$/,'$1')).filter(Boolean);
      if(/^(task_?id|任务号|任务编号|服务商任务ID|任务ID)$/i.test(rows[0]))rows.shift();
      if(!rows.length||rows.length>10000||rows.some(v=>/[,"\t]/.test(v)||v.length>200||/^[0-9.]+e[+-]?\d+$/i.test(v)))
        return notice('请检查列数、行数和任务号格式。只支持一列文本格式的任务号。');
      const paid=new Set(rows), byID=new Map();
      const data=await api('reconciliation/direct?'+new URLSearchParams({days:day,provider:group.provider,key_id:group.key_id}));
      if(!live(ticket))return;
      for(const r of data.items){if(!byID.has(r.task_id))byID.set(r.task_id,[]);byID.get(r.task_id).push(r)}
      for(const task of new Set([...paid,...byID.keys()])){
        const events=byID.get(task)||[], ok=events.some(e=>e.status==='completed');
        if(!paid.has(task)&&!ok)continue;
        const result=events.length>1?'同号多笔':!events.length?'仅上游有':!paid.has(task)?'仅系统成功':
          !ok||events[0].money!=='completed'?'状态待核':events[0].funded?'相符':'相符（仅统计）';
        direct.push({task,events,result,paid:paid.has(task)});
      }
      direct.sort((a,b)=>Number(a.result.startsWith('相符'))-Number(b.result.startsWith('相符')));
      notice('上游 '+paid.size+' 个任务号，去重 '+(rows.length-paid.size)+' 行，待核对 '+direct.filter(r=>!r.result.startsWith('相符')).length+' 个。相符只表示任务号及状态匹配。');
      showDirect(1);
    }catch(e){if(live(ticket))notice(e.message)}
  };
  q('#rec-scope').onchange=q('#rec-file').onchange=clear;
  q('#rec-save').onclick=()=>{
    const url=URL.createObjectURL(new Blob([JSON.stringify({mode,days:day,page,scope:mode==='direct'?groups[q('#rec-scope').selectedIndex]:Object.fromEntries(new URLSearchParams(filters)),items:visible},null,2)],{type:'application/json'}));
    const a=document.createElement('a');a.href=url;a.download='reconciliation-'+mode+'-'+page+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  };
  for(const el of panel.querySelectorAll('[data-mode]'))el.onclick=()=>switchMode(el.dataset.mode);
  q('#rec-days').onchange=()=>switchMode(mode);
  q('#rec-prev').onclick=()=>mode==='cases'?listing(page-1):showDirect(page-1);
  q('#rec-next').onclick=()=>mode==='cases'?listing(page+1):showDirect(page+1);
  form.onsubmit=e=>{e.preventDefault();listing()};
  q('#rec-close').onclick=()=>panel.close();
  panel.onclose=()=>{clear();groups=[];q('#rec-file').value='';q('#rec-scope').replaceChildren();form.reset()};
  button.onclick=()=>{
    if(!csrf)return;
    form.elements.application.value=adminApplication;
    panel.showModal();switchMode('cases');
  };
})();
