/* Admin dashboard overview, using the existing authenticated snapshot. */
(() => {
  const $=id=>document.getElementById(id);
  const labels={running:'Выполняется',succeeded:'Готово',failed:'Ошибка',
    cancelled:'Отменена',timed_out:'Таймаут',lost:'Связь потеряна'};
  const add=(parent,tag,value='',className='')=>{
    const el=document.createElement(tag);
    el.textContent=String(value);
    if(className)el.className=className;
    parent.append(el);return el;
  };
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
  function timing(job, now) {
    return jobTiming({status:job.status,createdAt:job.created_at,finishedAt:job.finished_at,
      timeoutKnown:job.timeout_known===true,timeoutSeconds:job.timeout_seconds,
      deadlineAt:job.deadline_at},now);
  }
  globalThis.AgentNetworkJobTiming=timing;
  function render(data){
    const jobs=(data.agents||[]).flatMap(agent=>
      (agent.jobs||[]).map(job=>({...job,agentName:agent.name})));
    jobs.sort((a,b)=>Number(b.status==='running')-Number(a.status==='running')||
      Number(b.created_at)-Number(a.created_at));
    $('jobs-count').textContent=jobs.filter(j=>j.status==='running').length+
      ' активных / '+jobs.length;
    const body=$('jobs-body');
    body.replaceChildren();
    if(!jobs.length){
      add(add(body,'tr'),'td','Команд пока нет.','table-empty').colSpan=9;
      return;
    }
    for(const job of jobs){
      const row=add(body,'tr');
      add(row,'td',job.name||'Shell command').title=job.job_id;
      add(row,'td',job.agentName||'—');
      const known=Object.hasOwn(labels,job.status);
      add(row,'td',known?labels[job.status]:'Неизвестно',
          'job-status'+(known?' '+job.status:''));
      add(row,'td',job.exit_code??'—');
      const times=timing(job,data.server?.now??Date.now()/1000);
      add(row,'td',times.start);
      add(row,'td',times.elapsed);
      add(row,'td',times.timeout);
      add(row,'td',times.deadline);
      const path=add(add(row,'td'),'code',job.log_path||'—','jobs-log-path');
      path.title=job.log_path||'';
    }
  }
  document.addEventListener('agent-network:snapshot',event=>render(event.detail));
})();
