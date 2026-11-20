'use strict';
(() => {
  const dialog = $('#task-center'), logs = $('#log-archive');
  let before = 0, logPage = 1, generation = 0, logGeneration = 0;
  function node(tag, label) {
    const element = document.createElement(tag);
    element.textContent = label;
    return element;
  }
  function filters(form) {
    const query = new URLSearchParams();
    for (const [name, value] of new FormData(form)) {
      if (!value) continue;
      if (name === 'start' || name === 'end') {
        const at = new Date(value + (name === 'end' ? 'T23:59:59' : 'T00:00:00'));
        query.set(name, Math.floor(at.getTime()/1000));
      } else query.set(name,value);
    }
    return query;
  }
  function clear() {
    generation++; logGeneration++;
    $('#task-rows').replaceChildren(); $('#archive-rows').replaceChildren();
    $('#task-query').reset(); $('#archive-query').reset();
    $('#task-message').textContent = ''; $('#archive-state').textContent = '';
    $('#task-more').hidden = true; $('#archive-more').hidden = true;
    logs.open = false;
  }
  async function loadTasks(append) {
    const ticket = ++generation;
    const params = filters($('#task-query'));
    if (!append) { before = 0; $('#task-rows').replaceChildren(); }
    if (before) params.set('before',before);
    $('#task-more').hidden = true;
    $('#task-message').textContent = '正在查询…';
    try {
      const data = await api('tasks?' + params);
      if (!dialog.open || ticket !== generation) return;
      const container = $('#task-rows');
      $('#task-message').textContent = !data.items.length && !container.children.length ? '当前条件下没有任务。' : '';
      for (const task of data.items) {
        const entry = document.createElement('details');
        entry.className = 'card';
        const summary = node('summary',task.username+' · '+task.model+' · '+task.status);
        const meta = node('p',date(task.created)+'　批次 '+task.batch+'　任务 '+task.idx);
        const prompt = node('p','');
        prompt.className = 'task-prompt';
        entry.append(summary,meta,prompt);
        entry.ontoggle = async () => {
          prompt.textContent = '';
          if (!entry.open) return;
          try {
            const result = await api('tasks/'+task.id);
            if (entry.isConnected && dialog.open && entry.open) prompt.textContent = result.prompt;
          } catch (err) { if (entry.open) prompt.textContent = err.message; }
        };
        container.append(entry);
        before = task.id;
      }
      $('#task-more').hidden = !data.more;
    } catch (err) { if (ticket === generation) $('#task-message').textContent = err.message; }
  }
  async function loadLogs(append) {
    const ticket = ++logGeneration;
    const form = $('#archive-query'), params = filters(form);
    if (!append) { logPage = 1; $('#archive-rows').replaceChildren(); }
    params.set('page',logPage);
    $('#archive-more').hidden = true;
    try {
      const result = await api('archive?'+params);
      if (!dialog.open || !csrf || ticket !== logGeneration) return;
      const verified = result.last_verified ? '最近回读校验成功 '+date(result.last_verified) : '等待首次归档校验';
      $('#archive-state').textContent = (result.error ? result.error+' · ' : '')+verified+' · 待归档任务正文 '+result.pending_tasks+' 条';
      for (const part of result.items) {
        const name = Array.from(form.elements.source.options).find(opt=>opt.value===part.source)?.text || part.source;
        const line = document.createElement('p');
        line.append(node('span',name+'　'+date(part.first_at)+' 至 '+date(part.last_at)+'　'+part.records+' 条　'));
        const download = node('button','下载 JSON');
        download.onclick = async () => {
          try {
            const data = await api('archive/'+part.digest);
            if (!dialog.open || !csrf || !line.isConnected) return;
            const link = document.createElement('a');
            link.href = URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));
            link.download = part.source+'-'+part.digest+'.json';
            link.click(); setTimeout(()=>URL.revokeObjectURL(link.href),3000);
          } catch(err) { $('#archive-state').textContent = err.message; }
        };
        line.append(download); $('#archive-rows').append(line);
      }
      if (!append && !result.items.length) $('#archive-rows').textContent = '当前条件下没有已归档的日志。';
      logPage++; $('#archive-more').hidden = !result.more;
    } catch(err) { if(ticket===logGeneration) $('#archive-state').textContent=err.message; }
  }
  $('#open-tasks').onclick = () => { clear(); logs.hidden = !csrf; dialog.showModal(); loadTasks(false); };
  $('#task-close').onclick = () => dialog.close();
  dialog.addEventListener('close',clear);
  $('#task-query').onsubmit = event => { event.preventDefault(); loadTasks(false); };
  $('#archive-query').onsubmit = event => { event.preventDefault(); loadLogs(false); };
  $('#task-more').onclick = () => loadTasks(true);
  $('#archive-more').onclick = () => loadLogs(true);
  logs.ontoggle = () => { if (logs.open && dialog.open && csrf) loadLogs(false); };
  window.addEventListener('studio-admin-auth', () => { if (dialog.open) dialog.close(); clear(); });
})();

