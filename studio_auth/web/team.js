'use strict';

let teamPage = 1, teamRequest = 0, editingOwner = null;

let teamApplication = '';
let teamPeriod = {period:'today'};
function renderTeamApplications(apps, selected='') {
  teamApplication = apps.includes(selected) ? selected : apps.length===1 ? apps[0] : '';
  const options = apps.length===2 ? ['', ...apps] : apps;
  const nav = $('#team-apps');
  nav.replaceChildren(...options.map(id=>{
    const button=document.createElement('button');
    button.textContent=id?appNames[id]:'合计';
    button.dataset.app=id;
    button.setAttribute('aria-pressed',String(id===teamApplication));
    return button;
  }));
  $('#open-tasks').hidden=!apps.includes('batch') || teamApplication==='studio';
  $('#team-scope').textContent=teamApplication
    ? '显示该应用已上报的生成次数。旧记录未标记应用时只计入合计。'
    : '合计包含尚未标记应用的历史用量。';
}
document.querySelector('#team-apps').onclick=event=>{
  const button=event.target.closest('[data-app]');
  if(!button||!accountCsrf||button.dataset.app===teamApplication)return;
  teamApplication=button.dataset.app;teamPage=1;
  $('#team-results').replaceChildren();safe(loadTeam);
};
function clearTeam() {
  teamApplication='';
  document.querySelector('#team-apps').replaceChildren();
  document.querySelector('#open-tasks').hidden=true;
  teamRequest++;
  teamPage = 1;
  teamPeriod = {period:'today'};
  document.querySelector('#team-filter').reset();
  document.querySelector('#team-start').required = document.querySelector('#team-end').required = false;
  document.querySelector('#team-end').setCustomValidity('');
  document.querySelector('#team-results').replaceChildren();
  document.querySelector('#team-quota').replaceChildren();
  document.querySelector('#team-quota').hidden = true;
  document.querySelector('#team-workspace').hidden = true;
  document.querySelector('#team-pager').hidden = true;
}

function usageCard(account, own, now) {
  const columns = ['completed', 'failed', 'pending', 'unknown'];
  const labels = ['成功', '明确失败', '处理中 / 待取回', '待确认'];
  const counts = columns.map(key => account.models.reduce((sum, model) => sum + model[key], 0));
  const executionFailures = account.models.reduce((sum, model) => sum + model.execution_failed, 0);
  const state = !account.enabled ? '已停用' : account.expires_at !== null && account.expires_at <= now ? '已到期' : '正常';
  const models = account.models.map(m => `<tr><td>${esc(m.model || '未记录模型')}</td><td>${m.kind==='video'?'视频':'图片'}</td>${columns.map(k => `<td>${m[k]}</td>`).join('')}<td>${m.execution_failed}</td></tr>`).join('');
  const period = account.usage_from ? `<p class="muted">可见用量自 ${esc(date(account.usage_from))} 起。</p>` : '';
  return `<article class="card usage-card"><div class="usage-title"><h3>${esc(account.username)}</h3><span class="badge ${state==='正常'?'':'bad'}">${state}</span>
    ${!own && account.enabled ? `<button class="disable-child" data-disable="${esc(account.username)}">停用子账号</button>` : ''}</div>
    <button data-billing-user="${esc(account.username)}">${own ? "余额与团队消费" : "余额与消费明细"}</button><dl>${labels.map((label,i)=>`<div><dt>${label}</dt><dd>${counts[i]}</dd></div>`).join('')}</dl>
    ${models ? `<p><strong>执行失败 ${executionFailures} 次</strong>，其中明确失败 ${counts[1]} 次，其余为执行报错后待核对或待取回的记录。</p>` : ''}
    ${period}${models ? `<details><summary>按模型查看</summary><div class="model-scroll"><table><thead><tr><th>模型</th><th>类型</th>${labels.map(v=>`<th>${v}</th>`).join('')}<th>执行失败</th></tr></thead><tbody>${models}</tbody></table></div></details>` : '<p class="muted">所选时段暂无生成记录。</p>'}</article>`;
}

const quotaTimes = n => n == null ? '不限额' : n + ' 次';

function renderTeamQuota(data) {
  const panel = $('#team-quota'), q = data.quota;
  const reset = q.next_reset_at == null ? '跨日保留，不自动重置' :
    new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', month:'numeric', day:'numeric',
      hour:'2-digit', minute:'2-digit', hourCycle:'h23'}).format(q.next_reset_at * 1000) + '（北京时间）';
  panel.hidden = false;
  panel.dataset.version = q.version || '';
  panel.dataset.mode = q.mode;
  panel.removeAttribute('aria-busy');
  const summary = data.total
    ? `<div><dt>组总额度</dt><dd>${quotaTimes(q.group_capacity)}</dd></div>
       <div><dt>我可用</dt><dd data-quota-free>${quotaTimes(q.free)}</dd></div>
       <div><dt>还能分配</dt><dd data-quota-allocatable>${quotaTimes(q.allocatable)}</dd></div>`
    : `<div><dt>我可用</dt><dd>${quotaTimes(data.self.quota.remaining)}</dd></div>`;
  panel.innerHTML = `<h2>${data.total ? '子账号额度分配' : '我的额度'}</h2>
    <dl class="quota-totals">${summary}<div><dt>下次刷新</dt><dd>${esc(reset)}</dd></div></dl>`;
  if (!data.total) return;
  const unlimited = q.group_capacity == null;
  const hint = q.mode === 'daily' ? '每天恢复到填写的次数。' : '分配次数跨日保留。';
  panel.insertAdjacentHTML('beforeend', `<p class="muted">填写每人的专属总次数。把 30 改成 50，就多分 20 次。${hint}${unlimited ? '留空表示不限额。' : ''}</p>
    <div class="quota-rows">${data.members.map(member => {
      const name = esc(member.username), share = member.quota;
      return `<form class="quota-row" data-user="${name}" data-saved="${share.base ?? ''}">
        <div><strong>${name}</strong><small data-quota-left>剩余 ${quotaTimes(share.remaining)}</small></div>
        <label>专属次数<input name="share" aria-label="${name} 专属次数" type="number" min="0" step="1" max="1000000000"
          ${unlimited ? 'placeholder="不限额"' : 'required'} value="${share.base ?? ''}"></label>
        <button type="submit" disabled>保存</button>
        ${share.extra ? `<small class="quota-extra">今日另有 ${share.extra} 次临时额度</small>` : ''}
        <output role="status"></output></form>`;
    }).join('')}</div>`);
}

const teamQuotaPanel = document.querySelector('#team-quota');
function updateShareButton(form) {
  const input = form.elements.share;
  form.querySelector('button').disabled = teamQuotaPanel.hasAttribute('aria-busy') ||
    input.value === form.dataset.saved || !input.validity.valid;
}
teamQuotaPanel.addEventListener('input', event => {
  const input = event.target;
  if (input.name !== 'share') return;
  updateShareButton(input.form);
  input.form.querySelector('output').textContent = '';
});
teamQuotaPanel.addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.target, panel = teamQuotaPanel;
  if (!accountCsrf || panel.getAttribute('aria-busy') === 'true') return;
  const input = form.elements.share, output = form.querySelector('output');
  const amount = input.value === '' ? null : input.valueAsNumber;
  panel.setAttribute('aria-busy', 'true');
  input.disabled = true;
  panel.querySelectorAll('form').forEach(updateShareButton);
  output.textContent = '正在保存…';
  try {
    const updated = await api('quotas/'+encodeURIComponent(form.dataset.user),
      {action:'set', amount, mode:panel.dataset.mode, version:panel.dataset.version});
    if (!form.isConnected) {
      if (accountCsrf) await loadTeam();
      return;
    }
    panel.dataset.version = updated.version;
    panel.querySelector('[data-quota-free]').textContent = quotaTimes(updated.unallocated_remaining);
    panel.querySelector('[data-quota-allocatable]').textContent = quotaTimes(updated.allocatable);
    form.dataset.saved = input.value = updated.base ?? '';
    form.querySelector('[data-quota-left]').textContent = '剩余 ' + quotaTimes(updated.remaining);
    output.textContent = '已保存';
  } catch (err) {
    if (form.isConnected) output.textContent = err.code === 'quota_changed' ? '额度已更新，请点页面上方的「刷新」后重新分配。' : err.message;
  } finally {
    if (form.isConnected) {
      panel.removeAttribute('aria-busy');
      input.disabled = false;
      panel.querySelectorAll('form').forEach(updateShareButton);
    }
  }
});

async function loadTeam() {
  const ticket = ++teamRequest;
  const {period} = teamPeriod;
  const params = new URLSearchParams({page:String(teamPage), ...teamPeriod});
  if(teamApplication)params.set('application',teamApplication);
  let data;
  try{data=await api('team/members?'+params);}
  catch(error){
    if(error.code!=='application_not_granted'||ticket!==teamRequest)throw error;
    params.delete('application');
    data=await api('team/members?'+params);
  }
  if (ticket !== teamRequest || !accountCsrf) return;
  renderTeamApplications(data.applications,data.application);
  const range = data.date_range;
  if (period !== 'custom' && $('#team-days').value === period) {
    $('#team-start').value = range?.start ?? '';
    $('#team-end').value = range?.end ?? '';
  }
  const rangeLabel = range ? (range.start === range.end ? range.start : range.start + ' 至 ' + range.end) + '（北京时间）' : '全部时间';
  $('#team-scope').textContent = '统计范围：' + rangeLabel + '。' + $('#team-scope').textContent;
  const pages = Math.max(1, Math.ceil(data.total / 50));
  if (teamPage > pages) { teamPage = pages; return loadTeam(); }
  renderTeamQuota(data);
  $('#team-results').innerHTML = '<h2>我的用量</h2>'+usageCard(data.self,true,data.server_time)
    +(data.total ? `<h2>直属子账号 <small>${data.total}</small></h2>`+data.members.map(m=>usageCard(m,false,data.server_time)).join('') : '');
  $('#team-pager').hidden = pages <= 1;
  $('#team-pages').textContent = `第 ${teamPage} / ${pages} 页`;
  $('#team-prev').disabled = teamPage <= 1;
  $('#team-next').disabled = teamPage >= pages;
}

const teamFilter = document.querySelector('#team-filter');
function customTeamDates() {
  $('#team-days').value = 'custom';
  $('#team-start').required = $('#team-end').required = true;
  $('#team-end').setCustomValidity('');
}
for (const input of teamFilter.querySelectorAll('input[type=date]')) input.oninput = customTeamDates;
function queryTeamDates() {
  const period = $('#team-days').value, start = $('#team-start'), end = $('#team-end');
  end.setCustomValidity(period === 'custom' && start.value > end.value ? '结束日期不能早于开始日期' : '');
  if (!teamFilter.reportValidity()) return;
  teamPeriod = period === 'custom' ? {period, start_date:start.value, end_date:end.value} : {period};
  teamPage = 1;
  safe(loadTeam);
}
document.querySelector('#team-days').onchange = () => {
  $('#team-end').setCustomValidity('');
  if ($('#team-days').value === 'custom') {
    customTeamDates();
    $('#team-start').focus();
    return;
  }
  $('#team-start').required = $('#team-end').required = false;
  queryTeamDates();
};
teamFilter.onsubmit = event => { event.preventDefault(); queryTeamDates(); };
document.querySelector('#team-prev').onclick = () => { teamPage--; safe(loadTeam); };
document.querySelector('#team-next').onclick = () => { teamPage++; safe(loadTeam); };
document.querySelector('#team-results').onclick = event => {
  const button = event.target.closest('[data-disable]');
  if (!button) return;
  const name = button.dataset.disable;
  if (!confirm(`停用子账号 ${name}？该子账号在各应用的登录都会被撤销，恢复使用需联系管理员。`)) return;
  safe(async () => {
    button.disabled = true;
    try {
      await api('team/members/'+encodeURIComponent(name)+'/disable', {});
      message('已停用 '+name);
      await loadTeam();
    } finally { button.disabled = false; }
  });
};

document.querySelector('#users').addEventListener('click', event => {
  const button = event.target.closest('[data-action="owner"]');
  if (!button) return;
  const name = rows[Number(button.dataset.index)].username;
  const dialog = $('#owner-editor'), form = $('#owner-form');
  editingOwner = null;
  form.reset();
  form.elements.history.disabled = true;
  $('#owner-error').textContent = '';
  $('#owner-title').textContent = '子账号归属 · '+name;
  $('#owner-save').disabled = true;
  dialog.showModal();
  safe(async () => {
    const result = await api('users/'+encodeURIComponent(name)+'/owner');
    if (!dialog.open || !csrf || $('#owner-title').textContent !== '子账号归属 · '+name) return;
    editingOwner = {name, previous:result.owner};
    form.elements.owner.value = result.owner;
    $('#owner-save').disabled = false;
    form.elements.owner.focus();
  });
});
document.querySelector('#owner-form [name=owner]').oninput = event => {
  const form = event.target.form;
  const value = event.target.value.trim().toLowerCase();
  form.elements.history.disabled = !editingOwner || !value || value === editingOwner.previous;
  if (form.elements.history.disabled) form.elements.history.checked = false;
};
document.querySelector('#owner-close').onclick = () => $('#owner-editor').close();
document.querySelector('#owner-form').onsubmit = async event => {
  event.preventDefault();
  if (!editingOwner) return;
  const {name, previous} = editingOwner, form = event.currentTarget;
  $('#owner-save').disabled = true;
  try {
    const owner = form.elements.owner.value.trim();
    await api('users/'+encodeURIComponent(name)+'/owner', {
      owner, previous_owner:previous, include_history:form.elements.history.checked
    });
    $('#owner-editor').close();
    message(owner ? `${name} 已分配给 ${owner}` : `已解除 ${name} 的归属`);
    await load();
  } catch(error) { $('#owner-error').textContent = error.message; }
  finally { $('#owner-save').disabled = false; }
};
