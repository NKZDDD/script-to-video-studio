'use strict';
(() => {
  const dialog = $('#billing-panel'), content = $('#billing-content'), error = $('#billing-error');
  let ticket = 0, account = '', page = 1, period = {}, application = '';
  const money = v => v == null ? '未定价' : '¥' + (v/10000).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:4});
  const seconds = ms => (ms/1000).toLocaleString('zh-CN',{maximumFractionDigits:3});
  const decimal = raw => {
    if (!/^\d+(\.\d{1,4})?$/.test(raw)) throw Error('请输入非负金额，最多四位小数');
    const [whole,part=''] = raw.split('.');
    const v = Number(whole)*10000 + Number(part.padEnd(4,'0'));
    if (!Number.isSafeInteger(v)) throw Error('金额过大');
    return v;
  };
  const table = (headers, rows) => rows.length ? '<div class="money-scroll"><table><thead><tr>'+
    headers.map(v=>'<th>'+esc(v)+'</th>').join('')+'</tr></thead><tbody>'+
    rows.map(cells=>'<tr>'+cells.map(v=>'<td>'+esc(v)+'</td>').join('')+'</tr>').join('')+
    '</tbody></table></div>' : '<p class="muted">所选范围暂无计费记录</p>';
  function begin(title) {
    $('#billing-title').textContent = title;
    error.textContent = '';
    content.replaceChildren();
    if (!dialog.open) dialog.showModal();
    return ++ticket;
  }
  function act(fn) {
    const id=ticket;
    Promise.resolve().then(fn).catch(e=>{if(id===ticket && dialog.open) error.textContent=e.message;});
  }
  function formAction(form, handler) {
    form.onsubmit=e=>{
      e.preventDefault();
      const b=e.submitter;
      if (b?.disabled) return;
      if (b) b.disabled=true;
      error.textContent='';
      act(async()=>{try {await handler(new FormData(form),b);} finally {if(b) b.disabled=false;}});
    };
  }
  $('#billing-close').onclick=()=>dialog.close();
  dialog.addEventListener('close',()=>{ticket++;content.replaceChildren();});

  async function pricing(customer='', seed={}) {
    const id=begin(customer?'客户定价 · '+customer:'模型定价');
    let data;
    try {data=await api('billing/prices?'+new URLSearchParams({customer}));}
    catch(e){if(id===ticket) error.textContent=e.message;return;}
    if(id!==ticket || !dialog.open) return;
    const rates=data.prices;
    content.innerHTML=(customer?'<button id="money-back">返回余额与消费</button>':'')+
      '<p>价格在提交时锁定。视频按元 / 秒，图片按元 / 张。'+
      (customer?'客户专价优先，主账号专价适用于其未单独定价的员工。':'默认价格适用于两款应用。')+'</p>'+
      '<form id="price-form" class="money-controls"><label>服务商 ID<input name="provider" required maxlength="64" list="money-providers"></label>'+
      '<label>模型 ID<input name="model" required maxlength="200" list="money-models"></label>'+
      '<label>计价单位<select name="kind"><option value="video">视频 · 元/秒</option><option value="image">图片 · 元/张</option></select></label>'+
      '<label>单价（元）<input name="rate" type="number" min="0" max="10000" step="0.0001" required></label>'+
      '<button class="primary">保存'+(customer?'客户专价':'默认价格')+'</button>'+
      '<button name="remove" type="submit" formnovalidate>删除此价格</button></form>'+
      '<datalist id="money-providers"></datalist><datalist id="money-models"></datalist>'+
      table(['服务商 ID','模型 ID','类型','适用范围','单价'],rates.map(r=>[r.provider,r.model,r.kind==='video'?'视频':'图片',r.special?'客户专价':'默认',money(r.rate)]));
    if(customer) $('#money-back').onclick=()=>act(statement);
    const form=$('#price-form'), f=form.elements;
    const known=[...rates,...(data.models||[])];
    function options(selector, values) {
      $(selector).replaceChildren(...Array.from(new Set(values), value => new Option(value,value)));
    }
    options('#money-providers', known.map(row => row.provider));
    function modelsForProvider() {
      const selected=f.provider.value.trim();
      options('#money-models',known.filter(row=>!selected || row.provider===selected).map(row=>row.model));
    }
    function currentPrice() {
      return rates.find(r=>r.provider===f.provider.value.trim() && r.model===f.model.value.trim() &&
        r.kind===f.kind.value && !!r.special===!!customer);
    }
    function fill() {const r=currentPrice();f.rate.value=r?r.rate/10000:'';f.remove.disabled=!r;}
    for(const key of ['provider','model','kind']){if(seed[key])f[key].value=seed[key]; f[key].onchange=fill;}
    f.provider.oninput=modelsForProvider;
    modelsForProvider();
    fill();
    content.querySelectorAll('tbody tr').forEach((tr,index)=>{
      const cell=tr.insertCell(),button=document.createElement('button'); button.textContent='选用';
      button.onclick=()=>{for(const k of ['provider','model','kind']) f[k].value=rates[index][k];fill();f.rate.focus();};
      cell.append(button);
    });
    formAction(form, async(values,b)=>{
      const remove=b===f.remove;
      if(remove && !confirm('删除这条定价？已提交任务保留原价。')) return;
      const payload={customer,provider:f.provider.value.trim(),model:f.model.value.trim(),kind:f.kind.value,
        rate:remove?null:decimal(f.rate.value),expected:currentPrice()?.rate??null};
      await api('billing/prices',payload);
      if(id===ticket) await pricing(customer,payload);
    });
  }

  async function statement() {
    const name=account, id=begin('余额与消费 · '+name);
    const path='billing/accounts/'+encodeURIComponent(name);
    const params=new URLSearchParams({...period,page});
    if(application) params.set('application',application);
    let data;
    try {data=await api(path+'?'+params);} catch(e){if(id===ticket) error.textContent=e.message;return;}
    if(id!==ticket || !dialog.open)return;
    const w=data.wallet;
    const editTitle=w.child?'员工专属余额':'团队总余额';
    const sum = field => data.models.reduce((amount,model)=>amount+(model[field]||0),0);
    const states={completed:'已结算',failed:'已释放',held:'待结算'};
    const stats=r=>[seconds(r.video_ms),r.images,money(r.cost),money(r.debited),money(r.held),r.unpriced];
    const labels=['成片秒数','图片张数','计价金额','实际扣款','预留金额','未定价笔数'];
    content.innerHTML='<p><strong>'+editTitle+'　'+(w.enabled?money(w.balance):'未开启计费管控')+'</strong>'+
      (w.enabled?'　'+(w.child?'可用':'主账号可用 / 可分配')+' '+money(w.free)+'　预留 '+money(w.held):'')+'</p>'+
      (data.editable?'<form class="money-controls" id="wallet-edit"><label>'+editTitle+'（元）<input name="amount" type="number" step="0.0001" min="0" required></label>'+
        '<button class="primary">保存余额</button>'+
        (!w.child && w.enabled?'<button name="disable" formnovalidate>停用金额管控</button>':'')+'</form>':'')+
      (data.admin?'<button id="money-special">设置客户专价</button>':'')+
      '<form class="money-controls" id="money-dates"><label>统计时间<select name="period"><option value="today">今天</option><option value="last7">最近 7 天</option><option value="last30">最近 30 天</option><option value="all">全部时间</option><option value="custom">自定义</option></select></label>'+
      '<label>开始日期<input type="date" name="start_date"></label><label>结束日期<input type="date" name="end_date"></label><button>查询</button></form>'+
      '<p>所选时段共 '+seconds(sum('video_ms'))+' 秒视频、'+sum('images')+' 张图片，实际扣款 '+money(sum('debited'))+'。</p>'+
      '<h3>按模型汇总</h3>'+table(['服务商','模型',...labels],data.models.map(r=>[r.provider,r.model,...stats(r)]))+
      '<h3>按员工汇总</h3>'+table(['员工',...labels],data.employees.map(r=>[r.username,...stats(r)]))+
      '<h3>任务消费明细</h3>'+table(['提交时间','员工','应用','服务商 / 模型','成片秒数 / 张数','单价','金额','状态','用量编号'],
        data.items.map(r=>[date(r.created),r.username,appNames[r.application],r.provider+' / '+r.model,
          r.kind==='video'?(r.actual_ms?seconds(r.actual_ms)+' 秒':'—'):(r.state==='completed'?r.units+' 张':'—'),
          money(r.rate),r.charged==null?'—':money(r.charged),
          r.needs_duration?'待核实成片时长':r.state==='completed'&&!r.funded?'仅统计':states[r.state],r.event_id]))+
      '<div class="pager"><button id="money-prev">上一页</button><span>第 '+page+' 页</span><button id="money-next">下一页</button></div>'+
      '<p class="muted">仅含新版记录。未开启余额管控时的已定价任务只统计金额。视频按成片时长结算，最高收取提交时的预留金额。</p>';
    if(data.editable){
      const form=$('#wallet-edit');
      form.elements.amount.value=w.enabled?w.balance/10000:'';
      formAction(form,async(_,b)=>{
        const amount=b?.name==='disable'?null:decimal(form.elements.amount.value);
        if(!confirm(amount==null?'停用此团队金额管控？':'将'+editTitle+'设为 '+money(amount)+'？')) return;
        await api(path+'/balance',{amount,expected:w.enabled?w.balance:null,owner:w.owner});
        if(id===ticket) await statement();
      });
    }
    if(data.admin) {
      $('#money-special').onclick=()=>act(()=>pricing(name));
      const tables=content.querySelectorAll('table');
      if(data.items.length) tables[tables.length-1].querySelectorAll('tbody tr').forEach((tr,i)=>{
        const row=data.items[i];
        if(!row.needs_duration) return;
        const button=document.createElement('button');
        button.textContent='核对成片时长';tr.lastChild.append(button);
        button.onclick=()=>act(async()=>{
          const value=prompt('请按已完成原任务的成片填写实际秒数（最多三位小数）');
          if(value===null)return;
          if(!/^\d+(\.\d{1,3})?$/.test(value)||Number(value)<=0)throw Error('请输入有效秒数');
          await api('billing/accounts/'+encodeURIComponent(row.username)+'/duration/'+row.event_id,{output_ms:Math.round(Number(value)*1000)});
          if(id===ticket) await statement();
        });
      });
    }
    const dates=$('#money-dates'), f=dates.elements;
    for(const k of ['period','start_date','end_date']) if(period[k]) f[k].value=period[k];
    for(const k of ['start_date','end_date']) f[k].oninput=()=>f.period.value='custom';
    formAction(dates,async()=>{
      const next={period:f.period.value};
      if(next.period==='custom'){
        if(!f.start_date.value||!f.end_date.value||f.start_date.value>f.end_date.value)throw Error('请核对开始和结束日期');
        Object.assign(next,{start_date:f.start_date.value,end_date:f.end_date.value});
      }
      period=next;page=1;await statement();
    });
    $('#money-prev').disabled=page<=1; $('#money-next').disabled=!data.more;
    $('#money-prev').onclick=()=>{page--;act(statement);}; $('#money-next').onclick=()=>{page++;act(statement);};
  }
  function openAccount(name,team) {
    account=name;page=1;period=team?{...teamPeriod}:{period:'today'};
    application=team?teamApplication:adminApplication;act(statement);
  }
  $('#billing-prices').onclick=()=>act(()=>pricing());
  $('#users').addEventListener('click',e=>{
    const b=e.target.closest('[data-action="billing"]');if(b)openAccount(rows[Number(b.dataset.index)].username,false);
  });
  $('#team-results').addEventListener('click',e=>{
    const b=e.target.closest('[data-billing-user]');if(b) openAccount(b.dataset.billingUser,true);
  });
})();
