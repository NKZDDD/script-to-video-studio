'use strict';

(() => {
  const dialog = document.querySelector('#quota-editor'), form = dialog.querySelector('form');
  const fields = form.elements, summary = dialog.querySelector('#quota-summary');
  let account = '', info = null, ticket = 0;
  const times = n => n == null ? '不限额' : n + ' 次';
  const endpoint = () => 'quotas/' + encodeURIComponent(account);

  function inputs() {
    const add = fields.action.value === 'add';
    fields.mode.disabled = info.child || add;
    document.querySelector('#quota-mode').hidden = fields.mode.disabled;
    const cycle = document.querySelector('#quota-cycle-note');
    cycle.hidden = !fields.mode.disabled;
    cycle.textContent = (info.child ? '沿用主账号周期 · ' : '当前周期 · ') +
      (info.mode === 'daily' ? '每日北京时间 00:00 重置' : '跨日保留');
    fields.unlimited.disabled = add || (info.child && info.group_capacity != null);
    fields.amount.disabled = !add && fields.unlimited.checked;
    document.querySelector('#quota-unlimited').hidden = fields.unlimited.disabled;
    document.querySelector('#quota-amount').hidden = fields.amount.disabled;
    fields.amount.min = add ? 1 : 0;
    document.querySelector('#quota-label').textContent = add ? '追加次数' : info.child ? '子账号专属次数' : '组总次数';
    document.querySelector('#quota-help').textContent = info.child
      ? '这份额度专供该子账号使用。主账号可以重新分配尚未使用的次数。'
      : '两款应用共用次数。每日额度于北京时间零点重置，当日追加同时到期。切换周期会为整组开启新周期。';
  }

  function render(data) {
    info = data;
    const detail = ['可用 ' + times(info.remaining), '已用 ' + times(info.spent), '预留中 ' + times(info.held)];
    if ('group_capacity' in info) detail.push('组总额度 ' + times(info.group_capacity),
      '组内已用及预留 ' + times(info.group_used), '主账号可用 ' + times(info.unallocated_remaining));
    detail.push(info.mode === 'daily' ? '每日重置' : '手动追加');
    if (info.extra) detail.push('当日追加 ' + times(info.extra));
    summary.textContent = detail.join(' · ');
    document.querySelector('#quota-fields').hidden = !info.editable;
    fields.action.value = 'set';
    fields.action.querySelector('[value="add"]').disabled = info.base == null;
    fields.mode.value = info.mode;
    fields.unlimited.checked = info.base == null;
    fields.amount.value = info.base ?? '';
    inputs();
  }

  async function open(name) {
    account = name;
    const id = ++ticket;
    info = null;
    document.querySelector('#quota-title').textContent = '生成次数额度 · ' + name;
    document.querySelector('#quota-error').textContent = '';
    document.querySelector('#quota-notice').textContent = '';
    summary.textContent = '正在读取额度…';
    document.querySelector('#quota-fields').hidden = true;
    dialog.showModal();
    try {
      const data = await api(endpoint());
      if (id === ticket && dialog.open) render(data);
    } catch (e) {
      if (id === ticket && dialog.open) summary.textContent = e.message;
    }
  }

  document.querySelector('#users').addEventListener('click', e => {
    const b = e.target.closest('[data-action="quota"]');
    if (b) open(rows[Number(b.dataset.index)].username);
  });
  fields.action.onchange = () => {
    fields.mode.value = info.mode;
    fields.amount.value = fields.action.value === 'add' ? '' : info.base ?? '';
    inputs();
  };
  fields.unlimited.onchange = inputs;
  document.querySelector('#quota-close').onclick = () => dialog.close();
  form.onsubmit = async e => {
    e.preventDefault();
    if (!info?.editable) return;
    const save = document.querySelector('#quota-save'), error = document.querySelector('#quota-error');
    const id = ticket;
    if (save.disabled) return;
    if (fields.action.value === 'set' && info.mode !== fields.mode.value &&
        !confirm('切换后整组将立即进入新周期，当前周期的用量仍保留在历史记录中。确认切换？')) return;
    save.disabled = true;
    error.textContent = '';
    const body = {action:fields.action.value, mode:fields.mode.value, version:info.version,
                  amount:fields.amount.disabled ? null : Number(fields.amount.value)};
    try {
      const data = await api(endpoint(), body);
      if (id === ticket && dialog.open) { render(data); document.querySelector('#quota-notice').textContent = '额度已保存'; }
    } catch (e) {
      if (id === ticket && dialog.open) error.textContent = e.message;
    } finally { save.disabled = false; }
  };
})();
