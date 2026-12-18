/* Pure metadata projections for the per-tab HUD. No secrets or message bodies. */
(() => {
  function newest(items, property) {
    return items.reduce((best, current) =>
      !best || Number(current[property]) > Number(best[property]) ? current : best, null);
  }

  function latestInteraction(snapshot, agentId, direction) {
    const outbound = direction === 'out';
    const own = outbound ? 'source' : 'target';
    const other = outbound ? 'target' : 'source';
    const candidates = (snapshot.edges || []).filter(edge => edge[own] === agentId);
    const latest = newest(candidates, 'last_message_at');
    if (!latest) return null;

    const peers = new Map((snapshot.agents || []).map(agent => [agent.agent_id, agent.name]));
    const recent = (snapshot.recent || []).find(message =>
      message.sender_id === (outbound ? agentId : latest.source) &&
      message.recipient_id === (outbound ? latest.target : agentId) &&
      Math.abs(Number(message.created_at) - Number(latest.last_message_at)) < 0.001
    );
    return {
      peer: peers.get(latest[other]) || (outbound ? 'Unknown recipient' : 'Unknown sender'),
      time: Number(latest.last_message_at),
      status: recent?.status || null,
      pending: Number(latest.pending_count || 0),
    };
  }

  function summarize(snapshot, agentId) {
    const agent = (snapshot?.agents || []).find(a => a.agent_id === agentId);
    if (!agent) return null;
    const channel = newest((snapshot.channels || []).filter(c =>
      c.agent_id === agentId && Boolean(c.connected)), 'last_seen');
    const outgoing = (snapshot.edges || []).filter(e => e.source === agentId);
    const sent = outgoing.reduce((sum, e) => sum + Number(e.recent_count || 0), 0);
    const group=snapshot.group_activity||{};
    const recent = [...(snapshot.recent || []).filter(message =>
      message.sender_id === agentId || message.recipient_id === agentId).map(message => ({
        direction: message.sender_id === agentId ? 'out' : 'in',
        peer: message.sender_id === agentId ? message.recipient_name : message.sender_name,
        time: Number(message.created_at),status:message.status,
      })),...(group.recent||[]).map(message=>({
        direction:message.sender_id===agentId?'out':'in',
        peer:'💬 '+message.conversation_name,
        time:Number(message.created_at),status:message.status,
      }))].sort((a,b)=>b.time-a.time).slice(0,4);
    function latest(direction) {
      const direct=latestInteraction(snapshot,agentId,direction);
      const room=direction==='out'?group.last_outbound:group.last_inbound;
      if(!room || (direct&&direct.time>=Number(room.created_at)))return direct;
      return {peer:'💬 '+room.conversation_name,time:Number(room.created_at),status:room.status,pending:0};
    }
    return {
      name: agent.name,
      role: agent.role || '',
      task: agent.current_task || '',
      taskStatus: agent.task_status || 'idle',
      todos: Array.isArray(agent.todos) ? agent.todos.map(t=>({
        id:String(t.todo_id||''),title:String(t.title||''),description:String(t.description||''),
        done:t.done===true,status:t.status,block_reason:t.block_reason,
      })) : null,
      workTree:Array.isArray(agent.work_tree)?agent.work_tree:null,
      jobs: visibleJobs(agent.jobs).map(j=>({
        name:j.name,status:j.status,exitCode:j.exit_code,
        createdAt:j.created_at,finishedAt:j.finished_at,
        timeoutKnown:j.timeout_known===true,timeoutSeconds:j.timeout_seconds??null,deadlineAt:j.deadline_at??null,
        ...(Array.isArray(j.steps)&&j.steps.length?{steps:j.steps.map(s=>({
          position:s.position,name:s.name,status:s.status,exitCode:s.exit_code,
          failFast:s.fail_fast===true,startedAt:s.started_at,finishedAt:s.finished_at,
        }))}:{}),
      })),
      online: !!agent.online,
      activeMcp: !!agent.active_mcp,
      lastMcp: Number(agent.last_mcp_activity) || null,
      lastPoll: Number(agent.last_poll_at) || null,
      pending: Number(agent.pending_messages || 0),
      sent24h: sent+Number(group.sent_count||0),
      sentCountIsLowerBound: !!snapshot.edgesTruncated || (snapshot.edges || []).length >= 100,
      lastOutbound: latest('out'),
      lastInbound: latest('in'),
      recent,
      adapter: channel ? {
        state: channel.state || 'unknown',
        lastSeen: Number(channel.last_seen) || null,
        lastWakeResult: channel.last_wake_result || '',
      } : null,
      lastWake: Number(agent.last_wake_at) || null,
      lastWakeResult: agent.last_wake_result || '',
      serverNow: Number(snapshot.server?.now) || null,
    };
  }

  function ago(timestamp, nowSeconds = Date.now() / 1000) {
    const value = Number(timestamp);
    if (!Number.isFinite(value) || value <= 0) return '—';
    const seconds = Math.max(0, Math.floor(nowSeconds - value));
    if (seconds < 5) return 'сейчас';
    if (seconds < 60) return seconds + ' сек';
    if (seconds < 3600) return Math.floor(seconds / 60) + ' мин';
    if (seconds < 86400) return Math.floor(seconds / 3600) + ' ч';
    return Math.floor(seconds / 86400) + ' д';
  }

  function duration(seconds, exact=false) {
    if (!Number.isFinite(seconds)) return '—';
    const value=Math.max(0,seconds);
    if (exact && value<60) return String(value)+' сек';
    const n=Math.floor(value);
    if(n<60)return n+' сек';
    const minutes=Math.floor(n/60);
    const remainder=exact?Math.round((value-minutes*60)*1000)/1000:n%60;
    if(n<3600)return minutes+' мин '+remainder+' сек';
    return Math.floor(n/3600)+' ч '+Math.floor(n%3600/60)+' мин '+remainder+' сек';
  }
  function timestamp(seconds) {
    if(!Number.isFinite(seconds))return '—';
    const date=new Date(seconds*1000);
    return Number.isFinite(date.getTime())?date.toLocaleString('ru-RU'):'—';
  }
  function jobTiming(job, now=Date.now()/1000) {
    const end=job.finishedAt??(job.status==='running'?now:null);
    const elapsed=Number.isFinite(end)&&Number.isFinite(job.createdAt)
      ? duration(end-job.createdAt):'—';
    const known=job.timeoutKnown===true;
    return {
      start:timestamp(job.createdAt),
      elapsed,
      timeout:!known?'Неизвестно':job.timeoutSeconds==null?'Без ограничения':duration(job.timeoutSeconds,true),
      deadline:timestamp(job.deadlineAt),
    };
  }
  function activeJobs(jobs) {
    return Array.isArray(jobs)?jobs.filter(job=>job?.status==='running'):[];
  }
  // Count actually running work, not completed or merely queued steps.
  // A running chain is counted as a job and its executing steps as subjobs.
  function jobActivity(jobs) {
    const active=activeJobs(jobs);
    let runningSteps=0,queuedSteps=0;
    for(const job of active) {
      const steps=Array.isArray(job.steps)?job.steps:[];
      runningSteps+=steps.filter(step=>step?.status==='running').length;
      queuedSteps+=steps.filter(step=>step?.status==='queued').length;
    }
    return {jobs:active.length,runningSteps,queuedSteps,total:active.length+runningSteps};
  }
  const jobLabels={running:'Выполняется',succeeded:'Завершено',failed:'Ошибка',
    cancelled:'Отменено',timed_out:'Таймаут',lost:'Связь потеряна',queued:'В очереди',skipped:'Пропущено'};
  function visibleJobs(jobs) {
    if(!Array.isArray(jobs))return [];
    // Preserve legacy active-only cards. Keep the last 3 terminal chains
    // visible, so fast chains and their failures do not disappear.
    const recent=jobs.filter(j=>j&&j.status!=='running'&&Array.isArray(j.steps)&&j.steps.length)
      .sort((a,b)=>(b.finished_at??b.finishedAt??0)-(a.finished_at??a.finishedAt??0)).slice(0,3);
    return [...activeJobs(jobs),...recent];
  }
  function stepProgress(steps) {
    const counts={total:steps.length,queued:0,running:0,succeeded:0,failed:0,skipped:0,cancelled:0};
    for(const s of steps) {
      if(['failed','timed_out','lost'].includes(s.status))counts.failed++;
      else if(['cancelled','skipped'].includes(s.status))counts[s.status]++;
      else if(['queued','running','succeeded'].includes(s.status))counts[s.status]++;
    }
    return counts;
  }
  function renderSteps(card,steps,add) {
    const c=stepProgress(steps);
    add(card,'div','job-step-summary',
      (c.succeeded+c.failed+c.cancelled)+'/'+c.total+' завершено · '+c.succeeded+' успешно · '+c.running+' выполняется · '+c.queued+' в очереди · '+c.failed+' ошибок'+
      (c.skipped?' · '+c.skipped+' пропущено':'')+(c.cancelled?' · '+c.cancelled+' отменено':''));
    const dots=add(card,'div','job-step-dots','');
    for(const step of steps) {
      const status=Object.hasOwn(jobLabels,step.status)?step.status:'unknown';
      const label=jobLabels[status]||'Неизвестно';
      const description=step.position+'. '+(step.name||'Шаг')+' — '+label+
        (step.exitCode!=null?' (exit '+step.exitCode+')':'')+
        (step.failFast?' · fail-fast':'');
      const dot=add(dots,'span','job-step-dot '+status,String(step.position));
      dot.title=description;
      dot.setAttribute('aria-label',description);
    }
    for(const step of steps.filter(s=>['running','failed','timed_out','lost','cancelled'].includes(s.status))) {
      const status=step.status;
      add(card,'div','job-step-line '+status,step.position+'. '+(step.name||'Шаг')+' — '+jobLabels[status]+
        (step.exitCode!=null?' (exit '+step.exitCode+')':''));
    }
  }
  // Render actual block elements, not whitespace-sensitive text. Shared by
  // popup and shadow HUD. Job names are untrusted and only use textContent.
  function renderActiveJobs(container, jobs, now, doc) {
    const active=visibleJobs(jobs);
    const signature=JSON.stringify(active.map(job=>[job,jobTiming(job,now)]));
    if(container.dataset?.jobSignature===signature)return active.length;
    if(container.dataset)container.dataset.jobSignature=signature;
    const scroll=container.scrollTop;
    const add=(parent,tag,className,value)=>{
      const node=doc.createElement(tag);
      node.className=className;
      node.textContent=value;
      parent.append(node);
      return node;
    };
    container.replaceChildren();
    for(const job of active) {
      const timing=jobTiming(job,now);
      const card=add(container,'div','job-card','');
      add(card,'div','job-name',String(job.name||'Команда'));
      add(card,'div','job-running '+(Object.hasOwn(jobLabels,job.status)?job.status:''),Object.hasOwn(jobLabels,job.status)?jobLabels[job.status]:'Неизвестно');
      if(Array.isArray(job.steps)&&job.steps.length)renderSteps(card,job.steps,add);
      const details=add(card,'div','job-details','');
      for(const [label,value] of [
        ['Запуск',timing.start],['Длительность',timing.elapsed],
        ['Таймаут',timing.timeout],['Дедлайн',timing.deadline]
      ]) {
        add(details,'span','job-label',label);
        add(details,'span','job-value',value);
      }
    }
    if(Number.isFinite(scroll))container.scrollTop=scroll;
    return active.length;
  }

  function renderCurrentJob(container,jobs,now,doc,stale=false) {
    // Prefer the newest running job; other running jobs stay one click away.
    const active=activeJobs(jobs);
    const job=newest(active,'createdAt');
    const timing=job?jobTiming(job,now):null;
    const signature=JSON.stringify([job,timing,stale]);
    if(container.dataset?.currentJobSignature===signature)return active.length;
    if(container.dataset)container.dataset.currentJobSignature=signature;
    container.replaceChildren();
    if(!job)return 0;
    const add=(parent,tag,cls,value)=>{
      const node=doc.createElement(tag);
      node.className=cls;node.textContent=value;parent.append(node);return node;
    };
    const card=add(container,'div','job-card current-job-card','');
    add(card,'div','job-name',String(job.name||'Команда'));
    add(card,'div','job-running running',stale?'Последние известные данные':'Выполняется · '+timing.elapsed);
    if(Array.isArray(job.steps)&&job.steps.length){
      const c=stepProgress(job.steps);
      const done=c.succeeded+c.failed+c.skipped+c.cancelled;
      add(card,'div','job-step-summary',done+'/'+c.total+' шагов · '+c.running+' выполняется · '+c.queued+' в очереди');
      const progress=add(card,'progress','ui-progress','');
      progress.max=c.total;progress.value=done;
      progress.setAttribute('aria-label','Прогресс текущей Job');
      const dots=add(card,'div','job-step-dots','');
      for(const step of job.steps){
        const status=Object.hasOwn(jobLabels,step.status)?step.status:'unknown';
        const description=step.position+'. '+(step.name||'Шаг')+' — '+(jobLabels[status]||'Неизвестно');
        const dot=add(dots,'span','job-step-dot '+status,String(step.position));
        dot.title=description;dot.setAttribute('aria-label',description);
      }
      for(const step of job.steps.filter(step=>step.status==='running'))
        add(card,'div','job-step-line running',step.position+'. '+(step.name||'Шаг'));
      if(c.failed)add(card,'div','job-step-line failed',c.failed+' ошибок');
    }
    return active.length;
  }

  // Shared read-only list; descriptions/paths/URLs are plain untrusted text.
  function renderTodos(container, todos, doc, workTree=null) {
    const items=Array.isArray(todos)?todos:[];
    const signature=JSON.stringify([todos??null,workTree]);
    if(container.dataset?.todoSignature===signature)return items.length;
    if(container.dataset)container.dataset.todoSignature=signature;
    container.replaceChildren();
    const append=(parent,tag,cls,text)=>{
      const el=doc.createElement(tag);el.className=cls;el.textContent=text;parent.append(el);return el;
    };
    if(!Array.isArray(todos)) {
      append(container,'div','todo-count','TODO недоступны');return 0;
    }
    append(container,'div','todo-count',items.filter(t=>t.done===true).length+' / '+items.length+' выполнено');
    if(!items.length&&!workTree?.length)return 0;
    for(const t of workTree||items){
      const row=append(container,'div','todo-item'+(t.done?' done':''),'');
      if(Number(t.depth)>0 && row.style)row.style.marginInlineStart=Math.min(12,Number(t.depth))*12+'px';
      const marker=t.done?'✓ ':t.status==='blocked'?'⏸ ':t.status==='in_progress'||t.status==='working'?'◐ ':t.status==='failed'?'! ':'○ ';
      append(row,'div','todo-title',marker+(t.kind==='task'?'Task: ':'')+String(t.title||''));
      if(t.block_reason)append(row,'div','todo-description','Блокер: '+String(t.block_reason));
      if(t.description){
        const details=append(row,'details','todo-description','');
        append(details,'summary','','Описание');
        append(details,'div','',String(t.description));
      }
    }
    return items.length;
  }

  // Presentation only: never use this projection to authorize a wake.
  function presentation(data={}) {
    const status=data.status||{};
    const todos=Array.isArray(status.todos)?status.todos:null;
    const jobs=activeJobs(status.jobs);
    const runningJobs=Array.isArray(status.jobs)?jobs.length:Number.isFinite(status.runningJobs)?status.runningJobs:0;
    const progress=todos?{done:todos.filter(t=>t.done===true).length,total:todos.length}:null;
    let label='Нет данных',tone='neutral',reason='Состояние неизвестно';
    if(data.stopReason==='conversation_too_large') {
      label='Контекст исчерпан';tone='danger';reason='Требуется перенос в другую беседу';
    } else if(data.loading) {
      label='Подключаюсь…';reason='Получаем состояние';
    } else if(data.active===false) {
      label='Остановлен';reason='PUSH выключен';
    } else if(data.error) {
      label='Нет связи';tone='warning';reason='Состояние может быть устаревшим';
    } else if(data.ui==='busy') {
      label='Генерация';tone='info';reason='ChatGPT обрабатывает запрос';
    } else if(data.ui==='draft') {
      label='Черновик';tone='warning';reason='PUSH ожидает свободный редактор';
    } else if(runningJobs) {
      label='Выполняет Job';tone='info';reason=runningJobs+' активных Jobs';
    } else if(status.taskStatus==='blocked') {
      label='Ожидает';tone='warning';reason='Задача заблокирована';
    } else if(status.taskStatus==='failed') {
      label='Ошибка задачи';tone='danger';reason='Задача отмечена как failed';
    } else if(status.taskStatus==='working') {
      label='В работе';tone='info';reason='Задача не завершена';
    } else if(data.ui==='idle') {
      label='Свободен';tone='success';reason='Чат готов к работе';
    } else if(status.taskStatus==='done') {
      label='Завершено';tone='success';reason='Задача завершена';
    } else if(status.taskStatus==='idle') {
      label='Нет активной задачи';reason='Состояние генерации неизвестно';
    }
    return {label,tone,reason,progress,runningJobs,
      pending:Number.isFinite(status.pending)?status.pending:null,
      connection:data.connected?'PUSH: канал открыт':'Нет PUSH-связи'};
  }

  function bindPaletteKeys(search,list) {
    const choices=()=>Array.from(list.children).filter(node=>!node.disabled&&!node.hidden);
    search.addEventListener('keydown',event=>{
      const buttons=choices();if(!buttons.length)return;
      if(event.key==='ArrowDown'||event.key==='ArrowUp'){
        event.preventDefault();event.stopPropagation();
        buttons[event.key==='ArrowDown'?0:buttons.length-1].focus();
      }else if(event.key==='Enter'){
        event.preventDefault();event.stopPropagation();buttons[0].click();
      }
    });
    list.addEventListener('keydown',event=>{
      if(!['ArrowDown','ArrowUp','Home','End'].includes(event.key))return;
      const buttons=choices();if(!buttons.length)return;
      const i=buttons.indexOf(event.target);
      const next=event.key==='Home'?0:event.key==='End'?buttons.length-1:
        (i+(event.key==='ArrowDown'?1:-1)+buttons.length)%buttons.length;
      event.preventDefault();event.stopPropagation();buttons[next].focus();
    });
  }

  const api = {jobActivity,renderCurrentJob,bindPaletteKeys,presentation,renderTodos,summarize, ago, latestInteraction, jobTiming, activeJobs, visibleJobs, stepProgress, renderActiveJobs};
  globalThis.AgentNetworkStatus = api;
  if (typeof module !== 'undefined') module.exports = api;
})();
