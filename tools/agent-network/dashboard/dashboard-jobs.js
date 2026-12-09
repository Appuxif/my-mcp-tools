/* Shared, paginated administrator Jobs history dialog. */
(() => {
  const $=id=>document.getElementById(id);
  const labels={running:'Выполняется',succeeded:'Готово',failed:'Ошибка',
    cancelled:'Отменена',timed_out:'Таймаут',lost:'Связь потеряна',queued:'В очереди',skipped:'Пропущено'};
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
  const dialog=$('jobs-dialog');
  let agentId=null,page=1,pages=1,generation=0,busy=false;
  const expandedChains=new Set();
  function empty(message){
    const body=$('jobs-body');
    body.replaceChildren();
    add(add(body,'tr'),'td',message,'table-empty').colSpan=9;
  }
  function pager(){
    $('jobs-page').textContent=page+' / '+pages;
    $('jobs-prev').disabled=busy||page<=1;
    $('jobs-next').disabled=busy||page>=pages;
    $('jobs-refresh').disabled=busy;
  }
  function render(data){
    const body=$('jobs-body');
    body.replaceChildren();
    if(!data.items.length)empty('Команд пока нет.');
    for(const job of data.items){
      const row=add(body,'tr');
      const nameCell=add(row,'td',job.name||'Shell command');
      nameCell.title=job.job_id;
      if(Array.isArray(job.steps)&&job.steps.length) {
        const details=add(nameCell,'details','','jobs-chain-details');
        details.open=expandedChains.has(job.job_id);
        details.addEventListener('toggle',()=>{
          if(details.open)expandedChains.add(job.job_id);else expandedChains.delete(job.job_id);
        });
        const done=job.steps.filter(s=>s.status==='succeeded').length;
        add(details,'summary',done+'/'+job.steps.length+' готово');
        for(const step of job.steps) {
          const known=Object.hasOwn(labels,step.status);
          const item=add(details,'div',step.position+'. '+step.name+' — '+(known?labels[step.status]:'Неизвестно')+
            (step.exit_code!=null?' (exit '+step.exit_code+')':''),'jobs-chain-step job-status'+(known?' '+step.status:''));
          item.title=step.log_path||'';
          if(step.log_path)add(item,'code',step.log_path,'jobs-log-path');
        }
      }
      add(row,'td',job.agent_name||'—');
      const known=Object.hasOwn(labels,job.status);
      add(row,'td',known?labels[job.status]:'Неизвестно',
          'job-status'+(known?' '+job.status:''));
      add(row,'td',job.exit_code??'—');
      const times=timing(job,data.now);
      add(row,'td',times.start);
      add(row,'td',times.elapsed);
      add(row,'td',times.timeout);
      add(row,'td',times.deadline);
      const path=add(add(row,'td'),'code',job.log_path||'—','jobs-log-path');
      path.title=job.log_path||'';
    }
    page=data.page;
    pages=data.pages;
    $('jobs-status').textContent=data.running+' активных / '+data.total;
    $('jobs-total').textContent='Всего: '+data.total+' · '+data.page_size+' на странице';
  }

  async function load(target=page,manual=false){
    if(!dialog.open || busy)return;
    const request=++generation;
    busy=true;
    if(manual){
      $('jobs-status').textContent='Загрузка…';
      $('jobs-scroll').scrollTop=0;
    }
    pager();
    try{
      const url=new URL('/api/v1/dashboard/jobs',location.origin);
      url.searchParams.set('page',String(target));
      if(agentId!==null)url.searchParams.set('agent_id',agentId);
      const response=await fetch(url.href,{cache:'no-store',credentials:'same-origin',
        headers:{Accept:'application/json'}});
      if(!response.ok)throw Error('HTTP '+response.status);
      const data=await response.json();
      if(!Array.isArray(data.items)||!Number.isSafeInteger(data.page)||
          !Number.isSafeInteger(data.pages)||data.page<1||data.page>data.pages)
        throw Error('Некорректный ответ сервера');
      if(request!==generation||!dialog.open)return;
      render(data);
    }catch(error){
      if(request!==generation||!dialog.open)return;
      $('jobs-status').textContent='Ошибка загрузки: '+String(error.message||error);
      if(manual){
        empty('Не удалось загрузить Jobs. Нажмите «Обновить».');
      }
    }finally{
      if(request===generation){
        busy=false;
        pager();
      }
    }
  }
  function open(detail={}){
    ++generation;
    busy=false;
    agentId=detail.agentId??null;
    page=pages=1;
    $('jobs-title').textContent=agentId===null?'Jobs всех агентов':'Jobs · '+(detail.agentName||agentId);
    $('jobs-meta').textContent='Сначала активные, затем последние завершённые · история за 7 дней';
    $('jobs-total').textContent='10 на странице';
    empty('Загрузка…');
    if(!dialog.open)dialog.showModal();
    document.body.classList.add('jobs-open');
    $('jobs-close').focus();
    void load(1,true);
  }
  function close(){
    if(dialog.open)dialog.close();
  }
  dialog.addEventListener('close',()=>{
    ++generation;
    busy=false;
    document.body.classList.remove('jobs-open');
  });
  dialog.addEventListener('click',event=>{
    if(event.target!==dialog)return;
    const bounds=dialog.getBoundingClientRect();
    if(event.clientX<bounds.left||event.clientX>bounds.right||
       event.clientY<bounds.top||event.clientY>bounds.bottom)close();
  });
  $('jobs-open').addEventListener('click',()=>open());
  $('jobs-close').addEventListener('click',close);
  $('jobs-refresh').addEventListener('click',()=>void load(page,true));
  $('jobs-prev').addEventListener('click',()=>{if(page>1)void load(page-1,true);});
  $('jobs-next').addEventListener('click',()=>{if(page<pages)void load(page+1,true);});
  document.addEventListener('agent-network:jobs-open',event=>open(event.detail));
  document.addEventListener('agent-network:snapshot',event=>{
    const counts=(event.detail.agents||[]).reduce((sum,agent)=>{
      sum.running+=agent.job_counts?.running||0;
      sum.total+=agent.job_counts?.total||0;
      return sum;
    },{running:0,total:0});
    $('jobs-count').textContent=counts.running+' активных / '+counts.total;
    if(dialog.open)void load();
  });
})();
