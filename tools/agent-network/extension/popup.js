const $ = id => document.getElementById(id);
const fields = ['name', 'role', 'purpose', 'description'];
let tabId;
let knownAgents=[];
let ownAgent=null;
let canCopyBootstrap=false;
let confirmedPreview=null;
let adminReady=false;
let selectedTeams=[];
let availableTeams=[];
const show = text => { $('status').textContent = text; $('action-feedback').textContent = String(text).split('\n')[0]; };
let overviewData=null,overviewStatus=null,overviewIdentity;
function drawOverview(){
  const entry=overviewData?.entry;
  const model=AgentNetworkStatus.presentation({active:entry?.active,connected:overviewData?.connected,ui:overviewData?.ui?.state,stopReason:entry?.stopReason,status:overviewStatus,error:overviewData?.error});
  $('overview-name').textContent=entry?.name||'Чат не привязан';
  $('overview-state').textContent=entry?model.label:'Не привязан';
  $('overview-state').setAttribute?.('data-tone',entry?model.tone:'neutral');
  $('overview-reason').textContent=entry?model.reason+' · '+model.connection:'Выбери или создай агента';
  $('overview-bound').hidden=!entry;
  $('start').hidden=!!entry?.active&&!!overviewData?.connected;
  $('start').textContent=!entry?'Привязать':entry.active?'Переподключить':'Продолжить';
  $('stop').hidden=!entry?.active;
  $('save-profile').hidden=!entry;
  $('agent-filter').hidden=!!entry;$('agent-filter-label').hidden=!!entry;
  $('overview-task').textContent=overviewStatus?.task||'Нет активной задачи';
  $('overview-pending').textContent=model.pending??'—';
  $('overview-jobs').textContent=overviewStatus?model.runningJobs:'—';
  $('overview-messages').textContent=overviewData?.chatSession?.total??'—';
  $('overview-progress-label').textContent=model.progress?'TODO '+model.progress.done+'/'+model.progress.total:'TODO · нет данных';
  $('overview-progress').max=model.progress?.total||1;
  $('overview-progress').value=model.progress?.done||0;
  $('overview-progress').hidden=!model.progress?.total;
  $('todo-autonomy-hint').textContent=entry?.todoAutonomy===false
    ? 'Автономность выключена. Входящие сообщения работают.'
    : entry?.todoPaused
      ? 'Приостановлено: три пробуждения без прогресса. Измени статус задачи или выключи и включи автономность.'
      : 'После 20 секунд простоя; не более 3 пробуждений без прогресса за подключение.';
}

const nameKey = name => name.trim().toLocaleLowerCase();
// Selection values must be unique even if stale local records share a name.
const agentOption = agent => knownAgents.filter(a=>a.name===agent.name).length>1
  ? agent.name+' ['+agent.agentId+']' : agent.name;
const chosenAgent = () => knownAgents.find(a=>agentOption(a)===$('name').value.trim());
function renderTeamEditor() {
  const box=$('team-members');
  box.replaceChildren();
  for (const name of selectedTeams) {
    const button=document.createElement('button');
    button.type='button';
    button.className='team-chip';
    button.textContent=name+(adminReady && ownAgent ? ' ×' : '');
    button.disabled=!adminReady || !ownAgent;
    if(!button.disabled) button.addEventListener('click',()=>{
      selectedTeams=selectedTeams.filter(other=>nameKey(other)!==nameKey(name));
      renderTeamEditor();
    });
    box.append(button);
  }
  const editable=!!adminReady && !!ownAgent;
  $('team-name').disabled=!editable;
  $('team-add').disabled=!editable;
  $('team-save').disabled=!editable || selectedTeams.length===0;
}
function updateTeamOptions(items) {
  availableTeams=Array.isArray(items)?items:[];
  const list=$('known-teams');
  list.replaceChildren();
  for (const team of availableTeams) {
    const option=document.createElement('option');
    option.value=team.name;
    list.append(option);
  }
}
async function refreshAdmin() {
  try {
    const data=await request('network:admin-status');
    adminReady=!!data.configured;
    updateTeamOptions(data.teams);
    selectedTeams=adminReady
      ? (data.agentTeams || []).map(t=>t.name)
      : (ownAgent?.teams || []).map(t=>t.name);
    $('admin-info').textContent=adminReady
      ? 'Администратор подключён. Управление командами доступно.'
      : 'Нет admin-token для этого сервера. Членство доступно только для просмотра.';
  } catch(error) {
    adminReady=false;
    selectedTeams=(ownAgent?.teams || []).map(t=>t.name);
    updateTeamOptions([]);
    $('admin-info').textContent='Ошибка авторизации: '+String(error.message||error);
  }
  renderTeamEditor();
}
const cancelPreview = () => {
  confirmedPreview=null;
  $('migration-confirm').hidden=true;
};
function fillExisting() {
  if (ownAgent) return;
  cancelPreview();
  const candidate=chosenAgent();
  for (const button of $('known-agents').children) {
    if (button.value) button.ariaPressed=String(!!candidate && button.value===agentOption(candidate));
  }
  if (candidate) {
    for(const field of ['role','purpose','description']) $(field).value=candidate[field]||'';
    for(const field of ['role','purpose','description']) $(field).disabled=true;
    $('agent-source').textContent=candidate.kind==='codex' && candidate.runtime
      ? 'Codex · '+(candidate.runtime.codex_lease_id || candidate.runtime.connected
          ? 'останови сессию перед переносом.'
          : 'можно перенести в ChatGPT.')+
        (candidate.runtime.chat_url?' Сохранённый чат: '+candidate.runtime.chat_url:'')
      : candidate.chatUrl
      ? 'Локальный агент · текущий чат: '+candidate.chatUrl+' · Можно перенести.'
      : candidate.kind==='chatgpt'
        ? 'Агент сервера · при привязке будет выдан отдельный токен для этого чата.'
        : 'Агент типа '+candidate.kind+' · к ChatGPT можно привязать только chatgpt.';
  } else {
    for(const field of ['role','purpose','description']) $(field).disabled=false;
    $('agent-source').textContent='Новое имя создаст агента после авторизации admin-token. Имя из списка перенесёт существующего.';
  }
}
function updateOptions(items) {
  knownAgents=Array.isArray(items)?items:[];
  const data=$('known-agents');
  data.replaceChildren();
  data.hidden=!!ownAgent;
  for(const agent of knownAgents) {
    const option=document.createElement('button');
    option.type='button';
    option.className='agent-choice';
    option.value=agentOption(agent);
    option.searchText=[agent.name,agent.role,agent.kind,(agent.teams||[]).map(t=>t.name).join(' ')].join(' ').toLocaleLowerCase();
    option.ariaPressed=String(option.value===$('name').value.trim());
    const title=document.createElement('span');
    title.className='agent-choice-name';
    title.textContent=option.value;
    const detail=document.createElement('small');
    detail.textContent=[agent.role,
      agent.chatUrl?(agent.active?'Привязан · включён':'Привязан · остановлен'):
        (agent.kind==='chatgpt'?'Агент сервера':agent.kind||'Агент сервера')].filter(Boolean).join(' · ');
    option.append(title,detail);
    option.addEventListener('click',()=>{
      if(ownAgent || !knownAgents.includes(agent))return;
      $('name').value=agentOption(agent);
      fillExisting();
    });
    data.append(option);
  }
  filterAgents();
  if(!knownAgents.length) {
    const empty=document.createElement('div');
    empty.className='agent-picker-empty';
    empty.textContent='Нет доступных агентов. Обнови список или проверь подключение к серверу.';
    data.append(empty);
  }
}

function filterAgents(){
  const q=String($('agent-filter').value||'').trim().toLocaleLowerCase();
  for(const option of $('known-agents').children)if(option.value)
    option.hidden=!!q&&!String(option.searchText||'').includes(q);
}

async function request(type, extra = {}) {
  const response = await chrome.runtime.sendMessage({ type, tabId, ...extra });
  if (!response?.ok) throw Error(response?.error || 'Ошибка расширения');
  return response;
}
let jobsRequest=0;
let jobsRefreshing=0;
async function refreshJobs() {
  const generation=++jobsRequest;
  $('jobs-section').hidden=!ownAgent?.agentId;
  $('todo-section').hidden=!ownAgent?.agentId;
  if(!ownAgent?.agentId){$('jobs-list').textContent='';AgentNetworkStatus.renderTodos($('todo-list'),null,document);return;}
  const aid=ownAgent.agentId;
  jobsRefreshing++;
  try {
    const r=await request('network:jobs');
    if(generation!==jobsRequest||ownAgent?.agentId!==aid)return;
    overviewStatus=r.status||{todos:r.todos,jobs:r.jobs};drawOverview();
    AgentNetworkStatus.renderTodos($('todo-list'),r.todos,document,r.status?.workTree);
    const list=$('jobs-list');
    const count=AgentNetworkStatus.renderActiveJobs(list,r.jobs,
      r.serverNow??Date.now()/1000,document);
    if(!count)list.textContent='Нет активных Jobs или недавних цепочек';
  }catch{if(generation===jobsRequest&&ownAgent?.agentId===aid){overviewData={...overviewData,error:'Статус недоступен'};drawOverview();if(!overviewStatus){$('jobs-list').textContent='Статус Jobs недоступен';AgentNetworkStatus.renderTodos($('todo-list'),null,document);}}}
  finally{jobsRefreshing--;}
}
async function refreshSchedule() {
  const section=$('schedule-section');
  section.hidden=!ownAgent?.agentId;
  if(section.hidden) return;
  const result=await request('network:schedule-get');
  const schedule=result.schedule;
  $('schedule-enabled').checked=!!schedule?.enabled;
  $('schedule-interval').value=String(schedule?.intervalMinutes||5);
  $('schedule-text').value=schedule?.text||'';
  $('schedule-run').disabled=!schedule?.enabled || !ownAgent.active;
  const last=schedule?.lastAttempt;
  $('schedule-info').textContent=last
    ? new Date(last.at).toLocaleString()+': '+last.reason
    : 'Запусков пока не было.';
}
async function refresh() {
  try {
    const s = await request('network:status');
    $('server').value = s.server;
    $('show-hud').disabled = !s.entry;
    $('unlink').disabled = !s.entry || !!s.pendingTransfer;
    $('repeat-bootstrap').disabled = !s.entry;
    canCopyBootstrap=!!s.entry?.agentId && !!s.entry?.chatUrl &&
      !s.pendingTransfer && !!s.entry?.bootstrapDone;
    $('copy-bootstrap').disabled=!canCopyBootstrap;
    $('cancel-deferred').hidden = !s.deferredBinding ||
      s.deferredBinding.state==='processing';
    $('cancel-deferred').textContent =
      (s.deferredBinding?.state==='recovery_required' ||
       s.deferredBinding?.state==='recovery_retry')
        ? 'Сбросить ожидание (сервер не изменится)'
        : 'Отменить ожидание чата';
    $('confirm-deferred').hidden =
      s.deferredBinding?.state!=='confirm_destination';
    $('confirm-deferred').disabled =
      s.deferredBinding?.state!=='confirm_destination';
    $('agent-id-row').hidden = !s.entry;
    $('agent-token-row').hidden = !s.entry;
    $('agent-id').value = s.entry?.agentId || '';
    ownAgent=s.entry||null;
    $('todo-autonomy').checked=ownAgent?.todoAutonomy!==false;
    $('todo-autonomy').disabled=!ownAgent;
    const identity=ownAgent?.agentId||null;
    if(identity!==overviewIdentity){overviewIdentity=identity;overviewStatus=null;$('agent-settings').open=!ownAgent;}
    if(s.pendingTransfer||s.deferredBinding)$('agent-settings').open=true;
    overviewData=s;drawOverview();
    const list=await request('network:available-agents');
    if(list.removedCurrent) return refresh(); // DB deletion invalidated this chat's old binding.
    updateOptions(list.items);
    $('catalog-info').textContent=list.synced
      ? '✓ Список синхронизирован с сервером · '+knownAgents.length+' агентов.'
      : list.syncError
        ? 'Не удалось синхронизировать каталог: '+list.syncError
        : 'Локально доступно: '+knownAgents.length+'. Каталог сервера доступен после подключения admin-token.';
    if (s.entry) {
      for (const field of fields) $(field).value = s.entry[field] || '';
      for(const field of ['role','purpose','description']) $(field).disabled=false;
      $('name').disabled = true;
      $('agent-source').textContent='Этот чат уже привязан к агенту.';
    } else {
      $('name').disabled = false;
      fillExisting();
    }
    show(s.entry
      ? [s.entry.name + ' · ' + (s.entry.active ? 'включён' : 'остановлен'),
         s.pendingTransfer
           ? 'Перенос в '+s.pendingTransfer.toChatUrl+
             ' ожидает подтверждения сервера. Токен исходного чата заблокирован.'
           : '',
         s.entry.stopReason==='conversation_too_large'
           ? 'Достигнута максимальная длина чата. Перенеси агента в новую беседу.' : '',
         s.chatSession
           ? 'ChatGPT · пользователь: '+(s.chatSession.gap?'≥':'')+s.chatSession.user+
             ' · ChatGPT: '+(s.chatSession.gap?'≥':'')+s.chatSession.assistant+
             ' · всего: '+(s.chatSession.gap?'≥':'')+s.chatSession.total+'\n'+
             (s.chatSession.late?'С начала наблюдения: ':'С привязки: ')+
             new Date(s.chatSession.startedAt).toLocaleString()+(s.chatSession.gap?' · возможен пропуск':'')
           : 'ChatGPT: ожидание метаданных конца беседы',
         'WebSocket: ' + (s.connected ? 'подключён' : 'отключён'),
         'Состояние: ' + (s.ui?.state || 'неизвестно'),
         'Сеть: ' + (s.ui?.network || 'нет данных') +
           ' · ' + (s.ui?.activeRequests ?? 0) + ' запросов',
         s.entry.bootstrapDone ? '' : 'Привязка ожидает подтверждения сервера'].filter(Boolean).join('\n')
      : s.deferredBinding
        ? s.deferredBinding.state==='failed'
          ? 'Отложенная привязка не удалась: '+s.deferredBinding.error+
            '\nОтмени ожидание и повтори привязку.'
          : s.deferredBinding.state==='confirm_destination'
            ? 'Подтверди целевую беседу: '+s.deferredBinding.targetUrl+
              '\nПривязка изменит токен или создаст агента только после этого подтверждения.'
            : s.deferredBinding.state==='processing'
              ? 'Привязка уже выполняется на сервере; отмена недоступна.'
              : s.deferredBinding.state==='recovery_retry'
                ? 'Восстановление временно невозможно: '+s.deferredBinding.error+
                  '\nРасширение автоматически повторит проверку сервера, когда связь появится. '+
                  'Операция привязки НЕ повторяется без подтверждения.'
                : s.deferredBinding.state==='recovery_required'
                ? 'После перезапуска результат операции неизвестен: '+
                  s.deferredBinding.error+
                  '\nМожно сбросить только локальное ожидание. Это НЕ отзовёт '+
                  'серверную привязку. Проверь каталог агентов и перепривяжи при необходимости.'
                : 'Привязка запланирована. Отправь первое сообщение в пустом чате. '+
                  'После появления ID беседы подтверди точный URL, чтобы исключить перенос в чужой чат.'
        : 'Этот чат пока не привязан к агенту. Выбери существующего по имени для переноса или создай нового.');
    await refreshAdmin();
    await refreshSchedule();
    await refreshJobs();
  } catch (e) { show(String(e.message || e)); }
}
function parseServer(raw) {
  const u = new URL(raw.trim());
  if (!['https:', 'http:'].includes(u.protocol) || u.username || u.password ||
      u.search || u.hash || !['', '/'].includes(u.pathname))
    throw Error('Укажи URL сервера без пути, логина, параметров и #.');
  const local = u.hostname === 'localhost' || u.hostname === '127.0.0.1' ||
    u.hostname === '[::1]' || /^10[.][0-9]+[.][0-9]+[.][0-9]+$/.test(u.hostname) ||
    /^192[.]168[.][0-9]+[.][0-9]+$/.test(u.hostname) ||
    /^172[.](1[6-9]|2[0-9]|3[01])[.][0-9]+[.][0-9]+$/.test(u.hostname);
  if (u.protocol === 'http:' && !local)
    throw Error('Для публичного удалённого сервера требуется HTTPS.');
  return u.origin;
}
async function grantOrigin(server) {
  const origin = parseServer(server) + '/*';
  const already = await chrome.permissions.contains({origins:[origin]});
  if (!already) {
    const granted = await chrome.permissions.request({origins:[origin]});
    if (!granted) throw Error('Доступ к выбранному серверу не разрешён.');
  }
}
document.addEventListener('DOMContentLoaded', async () => {
  if(chrome.storage?.local&&document.documentElement)
    void AgentNetworkTheme.page(chrome,document.documentElement,$('popup-theme'),error=>show(String(error.message||error))).refresh();
  const [tab] = await chrome.tabs.query({active:true,currentWindow:true});
  tabId = tab?.id;
  if (!tabId) {
    show('Не удалось определить активную вкладку.');
    return;
  }
  $('jobs-refresh').addEventListener('click',refreshJobs);
  $('agent-filter').addEventListener('input',filterAgents);
  $('save-profile').addEventListener('click',()=>$('start').click());
  const palette=$('popup-palette');
  const commands=[
    ['Показать HUD','show-hud'],['Открыть рабочую панель','open-side-panel'],
    ['Открыть Dashboard','open-dashboard'],['Настройки агента','agent-settings'],
    ['Расписание','schedule-section'],['Сервер','server-settings'],['Обновить каталог','refresh-agents']
  ];
  const renderPalette=()=>{
    const q=String($('popup-palette-search').value||'').toLocaleLowerCase();
    const list=$('popup-palette-list');list.replaceChildren();
    for(const [label,id] of commands.filter(([label])=>label.toLocaleLowerCase().includes(q))){
      const b=document.createElement('button');b.type='button';b.className='secondary';b.textContent=label;
      b.disabled=!!$(id).disabled||($(id).hidden&&id==='schedule-section');
      b.addEventListener('click',()=>{palette.close();const target=$(id);
        if(id.endsWith('-settings')||id==='schedule-section'){target.open=true;target.querySelector?.('summary')?.focus();}
        else target.click();});
      list.append(b);
    }
  };
  const openPalette=()=>{
    if(!palette.showModal)return;
    if(!palette.open)palette.showModal();
    $('popup-palette-search').value='';renderPalette();$('popup-palette-search').focus();
  };
  $('popup-palette-open').addEventListener('click',openPalette);
  $('popup-palette-close').addEventListener('click',()=>palette.close());
  $('popup-palette-search').addEventListener('input',renderPalette);
  AgentNetworkStatus.bindPaletteKeys($('popup-palette-search'),$('popup-palette-list'));
  document.addEventListener('keydown',event=>{
    if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='k'){event.preventDefault();openPalette();}
  });
  $('open-side-panel').addEventListener('click',()=>{
    if(!chrome.sidePanel?.open){show('Side Panel недоступен в этой версии Chrome');return;}
    chrome.sidePanel.open({tabId}).catch(error=>show(String(error.message||error)));
  });
  let updating=false,again=false;
  async function refreshLive(){
    if(document.hidden)return;
    if(updating){again=true;return;}
    updating=true;
    try{
      const s=await request('network:status');
      if(s.entry?.agentId!==ownAgent?.agentId||s.entry?.active!==ownAgent?.active||
         s.deferredBinding?.state!==overviewData?.deferredBinding?.state||
         s.deferredBinding?.targetUrl!==overviewData?.deferredBinding?.targetUrl||
         s.pendingTransfer?.toChatUrl!==overviewData?.pendingTransfer?.toChatUrl){
        await refresh();return;
      }
      overviewData=s;drawOverview();
      if(ownAgent?.agentId&&!jobsRefreshing)await refreshJobs();
    }catch{overviewData={...overviewData,error:'Статус недоступен'};drawOverview();}
    finally{updating=false;if(again){again=false;void refreshLive();}}
  }
  chrome.runtime.onMessage?.addListener(message=>{
    if(message?.type==='network:ui-invalidate'&&message.tabId===tabId)void refreshLive();
  });
  setInterval(()=>void refreshLive(),12000);
  $('refresh-agents').addEventListener('click',async()=>{
    $('refresh-agents').disabled=true;
    try { await refresh(); }
    catch(error) { $('catalog-info').textContent=String(error.message||error); }
    finally { $('refresh-agents').disabled=false; }
  });
  $('schedule-save').addEventListener('click',async()=>{
    $('schedule-save').disabled=true;
    try {
      await request('network:schedule-set',{schedule:{
        enabled:$('schedule-enabled').checked,
        intervalMinutes:Number($('schedule-interval').value),
        text:$('schedule-text').value,
      }});
      await refreshSchedule();
      $('schedule-info').textContent=$('schedule-enabled').checked
        ? 'Расписание включено и сохранено.' : 'Расписание отключено.';
    } catch(error) {
      $('schedule-info').textContent='Ошибка: '+String(error.message||error);
    } finally { $('schedule-save').disabled=false; }
  });
  $('schedule-run').addEventListener('click',async()=>{
    $('schedule-run').disabled=true;
    try {
      const result=await request('network:schedule-run');
      await refreshSchedule();
      $('schedule-info').textContent=result.reason;
    } catch(error) {
      $('schedule-info').textContent='Ошибка: '+String(error.message||error);
    } finally {
      $('schedule-run').disabled=!ownAgent?.active || !$('schedule-enabled').checked;
    }
  });
  $('save-server').addEventListener('click', async () => {
    $('save-server').disabled = true;
    try {
      const url = parseServer($('server').value);
      await grantOrigin(url);
      const res = await request('network:set-server', {server:url});
      await refresh();
      if (res.changed) show('Адрес сервера обновлён. Остановленная привязка к предыдущему серверу сброшена.');
    } catch (e) { show(String(e.message || e)); }
    finally { $('save-server').disabled = false; }
  });
  $('open-dashboard').addEventListener('click', async () => {
    try { await request('network:open-dashboard'); }
    catch (e) { show(String(e.message || e)); }
  });
  $('show-hud').addEventListener('click', async () => {
    $('show-hud').disabled=true;
    try {
      await request('network:show-hud');
      show('Плавающее окно открыто для этой беседы.');
    } catch (e) { show(String(e.message || e)); }
    finally { $('show-hud').disabled=false; }
  });
  $('admin-connect').addEventListener('click', async()=>{
    $('admin-connect').disabled=true;
    try {
      const secret=$('admin-token').value.trim();
      await request('network:admin-connect',{adminToken:secret});
      $('admin-token').value=''; // Never leave the secret in popup DOM.
      await refreshAdmin();
    } catch(error) {
      $('admin-info').textContent='Ошибка: '+String(error.message||error);
    } finally { $('admin-connect').disabled=false; }
  });
  $('admin-clear').addEventListener('click', async()=>{
    try {
      await request('network:admin-clear');
      $('admin-token').value='';
      await refreshAdmin();
    } catch(error) { $('admin-info').textContent=String(error.message||error); }
  });
  $('team-add').addEventListener('click',()=>{
    const raw=$('team-name').value.trim();
    const known=availableTeams.find(t=>nameKey(t.name)===nameKey(raw));
    const name=known?.name || raw;
    if(!name || name.length>64 || /[\x00-\x1f,]/.test(name) ||
       selectedTeams.length>=12) {
      $('admin-info').textContent='Необходимо имя команды до 64 символов (максимум 12).';
      return;
    }
    if(!selectedTeams.some(existing=>nameKey(existing)===nameKey(name)))
      selectedTeams.push(name);
    $('team-name').value='';
    renderTeamEditor();
  });
  $('team-name').addEventListener('keydown',event=>{
    if(event.key==='Enter') {
      event.preventDefault();
      $('team-add').click();
    }
  });
  $('team-save').addEventListener('click',async()=>{
    $('team-save').disabled=true;
    try {
      const result=await request('network:admin-set-teams',{teams:selectedTeams});
      selectedTeams=(result.agent.teams||[]).map(t=>t.name);
      await refreshAdmin();
      $('admin-info').textContent='Команды агента сохранены.';
    } catch(error) {
      $('admin-info').textContent='Ошибка сохранения: '+String(error.message||error);
      renderTeamEditor();
    }
  });
  $('name').addEventListener('input', fillExisting);
  for(const field of ['role','purpose','description'])
    $(field).addEventListener('input', cancelPreview);
  $('cancel-deferred').addEventListener('click',async()=>{
    try {
      const result=await request('network:cancel-deferred');
      await refresh();
      show(result.cancelled
        ? 'Ожидание создания чата отменено.'
        : result.reason==='in_progress'
          ? 'Привязка уже выполняется на сервере. Отмена невозможна.'
          : result.reason==='recovery_reset'
            ? 'Сброшена только локальная операция. На сервере привязка могла '+
              'успеть завершиться — проверь каталог, затем перепривяжи при необходимости.'
            : 'Отложенная операция уже завершена или отменена.');
    } catch(error) {show(String(error.message||error));}
  });
  $('confirm-deferred').addEventListener('click',async()=>{
    const status=await request('network:status');
    const target=status.deferredBinding?.targetUrl;
    if(!target || status.deferredBinding.state!=='confirm_destination') {
      await refresh();
      show('Открой беседу с актуальным ID перед подтверждением.');
      return;
    }
    $('confirm-deferred').disabled=true;
    try {
      const result=await request('network:confirm-deferred',{
        expectedDestination:target,
      });
      await refresh();
      show(result.linked
        ? 'Агент привязан к подтверждённому чату без отправки инструкций.'
        : 'Привязка не подтверждена сервером.');
    } catch(error) {
      await refresh();
      show('Привязка не завершена: '+String(error.message||error));
    } finally {
      $('confirm-deferred').disabled=false;
    }
  });
  $('cancel-migration').addEventListener('click', () => {
    cancelPreview();
    show('Перенос отменён. Исходный агент остался в прежнем чате.');
  });
  $('confirm-migration').addEventListener('click', async () => {
    if(!confirmedPreview) return;
    const preview=confirmedPreview;
    if(preview.takeover && !confirm(
      'ВНИМАНИЕ: агент сейчас активен в другом чате: '+
      preview.serverSourceChatUrl+
      '. Подтвердить отключение ИМЕННО ЭТОГО чата и перенос агента сюда?'
    )) return;
    $('confirm-migration').disabled=true;
    $('start').disabled=true;
    try {
      show('Привязываю агента к новому чату без отправки сообщений…');
      const result=await request('network:migrate',{
        agentId:preview.agentId,fromChatUrl:preview.fromChatUrl,
        expectedDestination:preview.toChatUrl,
        expectedServerTokenId:preview.serverSourceTokenId,
        expectedServerChatUrl:preview.serverSourceChatUrl,
        allowTakeover:preview.takeover===true,
      });
      cancelPreview();
      await refresh();
      show(result.deferred
        ? 'Перенос '+result.name+' запланирован. Отправь первое сообщение в этом чате, '+
          'затем подтверди его точный URL в расширении — даже если ChatGPT занят.'
        : 'Агент '+result.name+' перенесён без отправки инструкций. ID и история Agent Network сохранены.'+
          (result.connectionWarning ? '\n'+result.connectionWarning : ''));
    } catch(error) { show(String(error.message||error)); }
    finally {
      $('confirm-migration').disabled=false;
      $('start').disabled=false;
    }
  });
  $('start').addEventListener('click', async () => {
    $('start').disabled = true;
    try {
      const candidate=!ownAgent ? chosenAgent() : null;
      const profile = Object.fromEntries(fields.map(f => [f, $(f).value.trim()]));
      if(candidate) profile.name=candidate.name;
      if (!profile.name || !profile.role) throw Error('Укажи имя и роль.');
      if(!candidate && [...profile.name].length>64)
        throw Error('Имя нового агента не должно превышать 64 символа.');
      if(!candidate && knownAgents.some(agent=>agent.name===profile.name))
        throw Error('Выбери агента с конкретным Agent ID из списка.');
      if(candidate?.kind==='codex' && candidate.runtime) {
        const preview=await request('network:runtime-migration-preview',{agentId:candidate.agentId});
        if(!confirm('Перенести '+preview.name+' из Codex в '+preview.toChatUrl+
          '? Сессия Codex должна быть остановлена. ID, история задач и сохранённый контекст останутся; прежние полномочия будут отозваны.'))return;
        await request('network:start',{profile:{...profile,agentId:preview.agentId,
          runtimeMigration:preview.runtime,runtimeDestination:preview.toChatUrl,
          runtimeServer:preview.server}});
        await refresh();
        return;
      }
      if(candidate?.chatUrl) {
        const preview=await request('network:migration-preview',{
          name:candidate.name,agentId:candidate.agentId,
        });
        confirmedPreview=preview;$('agent-settings').open=true;
        $('migration-description').textContent=
          'Перенести '+preview.name+' из '+preview.fromChatUrl+
          ' в этот чат? Старый чат перестанет получать PUSH-сообщения.'+
          (preview.takeover
            ? '\nВНИМАНИЕ: на сервере агент сейчас привязан к ДРУГОМУ чату: '+
              preview.serverSourceChatUrl+
              '. Перенос отключит этот действующий чат. Будет дополнительное подтверждение.'
            : '')+
          (preview.rotatesPrimary
            ? '\nУ этого старого агента основной токен. При успешном переносе '+
              'сервер автоматически отзовёт его и выдаст новый токен '+
              'только этому чату. Другие клиенты со старым токеном потеряют доступ.'
            : '');
        $('migration-confirm').hidden=false;
        show('Проверь перенос и нажми «Подтвердить перенос».');
        return;
      }
      if(candidate && candidate.kind!=='chatgpt')
        throw Error('Агент типа '+candidate.kind+' не предназначен для ChatGPT. Создай ChatGPT-агента в Dashboard.');
      cancelPreview();
      show(candidate?'Привязываю агента и получаю токен…':'Регистрирую агента…');
      const toBind={
        ...profile,...(candidate?{agentId:candidate.agentId}:{}),
      };
      try {
        await request('network:start',{profile:toBind});
      } catch(error) {
        if(!candidate || !String(error.message||error).includes('active binding'))
          throw error;
        if(!confirm('Этот агент уже привязан к другому чату на сервере. '+
          'Перепривязать его сюда? Прежний токен будет отозван, а PUSH '+
          'в другом чате отключится.'))
          throw Error('Перепривязка отменена.');
        await request('network:start',{profile:{...toBind,rebind:true}});
      }
      const state=await request('network:status');
      await refresh();
      if(state.deferredBinding)
        show('Привязка запланирована: отправь первое сообщение, чтобы ChatGPT создал ID чата. '+
             'После этого подтверди фактический URL беседы; инструкции не отправляются.');
    } catch (e) { show(String(e.message || e)); }
    finally { $('start').disabled = false; }
  });
  $('copy-agent-id').addEventListener('click', async () => {
    if(!ownAgent?.agentId)return;
    try {
      await navigator.clipboard.writeText(ownAgent.agentId);
      show('Agent ID скопирован.');
    } catch(error) {
      $('agent-id').focus();
      $('agent-id').select();
      show('Выделен Agent ID. Скопируйте его вручную.');
    }
  });
  $('agent-token-apply').addEventListener('click', async () => {
    if(!ownAgent?.agentId)return;
    const token=$('agent-token-new').value.trim();
    if(!token) {show('Вставьте новый токен.');return;}
    $('agent-token-apply').disabled=true;
    try {
      await request('network:update-token',{token});
      $('agent-token-new').value='';
      show('Токен расширения обновлён. Отправьте агенту новые credentials или нажмите «Напомнить агенту контекст».');
    } catch(error) {
      show('Ошибка обновления токена: '+String(error.message||error));
    } finally {
      $('agent-token-apply').disabled=false;
    }
  });
  $('copy-bootstrap').addEventListener('click', async () => {
    if(!canCopyBootstrap || !ownAgent?.agentId)return;
    $('copy-bootstrap').disabled=true;
    try {
      const result=await request('network:copy-bootstrap',{
        expectedAgentId:ownAgent.agentId,expectedChatUrl:ownAgent.chatUrl,
      });
      if(typeof result.text!=='string' || !result.text)
        throw Error('Пустые инструкции');
      await navigator.clipboard.writeText(result.text);
      show('Инструкции скопированы. Текст содержит приватный токен агента.');
    } catch(error) {
      // Do not expose clipboard content or credentials in status/error output.
      show('Не удалось скопировать инструкции. Проверьте привязку и доступ к буферу обмена.');
    } finally {
      $('copy-bootstrap').disabled=!canCopyBootstrap;
    }
  });
  $('repeat-bootstrap').addEventListener('click', async () => {
    if(!ownAgent?.agentId)return;
    $('repeat-bootstrap').disabled=true;
    try {
      await request('network:repeat-bootstrap');
      show('Стартовое сообщение с данными агента повторно отправлено в чат.');
    } catch(error) {
      show('Не удалось отправить инструкции: '+String(error.message||error));
    } finally {
      $('repeat-bootstrap').disabled=false;
    }
  });
  $('unlink').addEventListener('click',async()=>{
    if(!ownAgent) return;
    if(!confirm('Отвязать '+ownAgent.name+' от этого чата? PUSH остановится, а отдельный токен привязки будет отозван.')) return;
    $('unlink').disabled=true;
    try {
      const result=await request('network:unlink');
      await refresh();
      show(result.legacyTokenNotRevoked
        ? 'Агент отвязан. ВАЖНО: старая привязка использовала основной токен. '+
          'Чтобы отозвать его, вручную перевыпусти токен в Dashboard.'
        : 'Агент отвязан, токен чата отозван.');
    } catch(error) {
      show('Ошибка отвязки: '+String(error.message||error));
    } finally { $('unlink').disabled=!ownAgent; }
  });
  $('stop').addEventListener('click', async () => {
    try { await request('network:stop'); await refresh(); }
    catch (e) { show(String(e.message || e)); }
  });
  $('todo-autonomy').addEventListener('change',async()=>{
    const input=$('todo-autonomy');input.disabled=true;
    try {
      await request('network:todo-autonomy',{enabled:input.checked,expectedAgentId:ownAgent?.agentId});
      await refresh();
    } catch(error){show(String(error.message||error));input.checked=ownAgent?.todoAutonomy!==false;}
    finally{input.disabled=!ownAgent;}
  });
  if (!tab?.url?.startsWith('https://chatgpt.com/')) $('start').disabled = true;
  await refresh();
});
