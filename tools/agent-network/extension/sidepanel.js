/* Trusted, read-only workspace. No stored credentials in the panel DOM. */
const $=id=>document.getElementById(id);
const tabs=['agents','chats','jobs','history'];
let page='agents',activeTab=null,context=null,items=[],epoch=0,loading=false,refreshAgain=false;
let peerId='',before='',chatEpoch=0,historyEpoch=0,chatLoading=false;
const messages=new Set();
function add(parent,tag,cls,text){
  const node=document.createElement(tag);
  if(cls)node.className=cls;
  if(text!==undefined)node.textContent=String(text);
  parent.append(node);return node;
}
function notice(id,text){$(id).replaceChildren();add($(id),'p','ui-muted',text);}
async function request(type,fields={}){
  if(activeTab?.id==null)throw Error('Нет активной вкладки');
  const result=await chrome.runtime.sendMessage({type,tabId:activeTab.id,...fields});
  if(!result?.ok)throw Error(result?.error||'Нет связи');
  return result;
}
function selectOptions(select,entries,value){
  select.replaceChildren();
  for(const [key,label] of entries){const option=add(select,'option','',label);option.value=key;}
  if(entries.some(([key])=>key===value))select.value=value;
}
function choosePage(next){
  if(!tabs.includes(next))return;
  page=next;
  for(const tab of tabs){
    $('panel-'+tab).hidden=tab!==page;
    $('tab-'+tab).setAttribute('aria-selected',String(tab===page));
    $('tab-'+tab).tabIndex=tab===page?0:-1;
  }
  if(page==='chats'&&!chatLoading)void loadPeers();
  else if(page==='history')void loadHistory();
}
let agentSignature=null;
function renderAgents(){
  const query=$('agent-search').value.trim().toLocaleLowerCase();
  const kind=$('kind-filter').value;
  const list=$('agent-list');
  const filtered=items.filter(a=>{
    const names=(a.teams||[]).map(t=>t.name).join(' ');
    return (!kind||(kind==='other'?!['chatgpt','codex','telegram'].includes(a.kind):a.kind===kind))&&
      [a.name,a.role,a.kind,names].join(' ').toLocaleLowerCase().includes(query);
  });
  // Preserve cards and focus across unchanged metadata refreshes.
  const signature=JSON.stringify([context?.historyAvailable,context?.ownId,context?.server,
    filtered.map(a=>[a.agentId,a.name,a.role,a.kind,a.teams,a.chatUrl,a.local,a.active,a.ui,a.error,
      a.stopReason,a.connected,a.taskKnown,a.runningJobs,a.status?.task,a.status?.taskStatus,
      a.status?.pending,a.status?.todoProgress,a.status?.todos?.map(t=>[t.id,t.done])])]);
  if(signature===agentSignature)return;
  agentSignature=signature;list.replaceChildren();
  for(const agent of filtered){
    const card=add(list,'article','agent-card');
    const head=add(card,'div','agent-head');
    add(head,'strong','',agent.name);
    add(head,'span','agent-kind',agent.kind==='chatgpt'?'ChatGPT':agent.kind==='codex'?'Codex':agent.kind);
    add(card,'div','ui-muted',[agent.role,(agent.teams||[]).map(t=>t.name).join(', ')].filter(Boolean).join(' · '));
    const status=agent.status||{};
    const model=AgentNetworkStatus.presentation({status,active:agent.local?agent.active:undefined,
      connected:agent.connected,ui:agent.ui,stopReason:agent.stopReason,error:agent.error});
    const state=add(card,'div','ui-state',agent.taskKnown?model.label:agent.connected?'Подключён':'Состояние неизвестно');
    state.dataset.tone=agent.taskKnown?model.tone:'neutral';
    add(card,'div','agent-task',status.task||(agent.taskKnown?'Нет текущей задачи':'Задача недоступна'));
    const progress=status.todoProgress||model.progress;
    if(progress?.total){
      add(card,'div','ui-muted','TODO '+progress.done+'/'+progress.total);
      const bar=add(card,'progress','ui-progress');bar.max=progress.total;bar.value=progress.done;bar.setAttribute('aria-label','Прогресс TODO');
    }
    const counts=[];
    if(model.pending!==null)counts.push(model.pending+' входящих');
    if(Number.isFinite(agent.runningJobs))counts.push(agent.runningJobs+' Jobs');
    if(counts.length)add(card,'div','ui-muted',counts.join(' · '));
    const actions=add(card,'div','agent-actions');
    if(agent.chatUrl){
      const open=add(actions,'button','','Открыть чат');
      open.addEventListener('click',()=>void request('network:workspace-open-agent',{agentId:agent.agentId,expectedServer:context?.server}).catch(showError));
    }
    const history=add(actions,'button','','Задачи');history.disabled=!context?.historyAvailable;
    history.addEventListener('click',()=>{$('history-agent').value=agent.agentId;choosePage('history');});
    if(agent.agentId===context?.ownId){
      const own=add(actions,'button','','Переписка');own.addEventListener('click',()=>choosePage('chats'));
    }
  }
  if(!filtered.length)notice('agent-list',items.length?'Нет совпадений':'Нет доступных агентов');
}
function showError(error){$('updated').textContent=String(error.message||error);}
function clearPrivate(){
  agentSignature=null;
  chatEpoch++;historyEpoch++;peerId='';before='';chatLoading=false;messages.clear();
  $('peer-select').replaceChildren();$('chat-list').replaceChildren();$('history-list').replaceChildren();
  $('jobs-list').replaceChildren();delete $('jobs-list').dataset.jobSignature;
  $('todo-list').replaceChildren();delete $('todo-list').dataset.todoSignature;
  $('chat-older').hidden=true;
}
async function refresh(){
  if(document.hidden)return;
  if(loading){refreshAgain=true;return;}
  loading=true;
  const generation=++epoch;
  try{
    const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
    if(!tab?.id)throw Error('Нет активной вкладки');
    if(activeTab?.id!==tab.id||activeTab?.url!==tab.url){clearPrivate();items=[];context=null;renderAgents();}
    activeTab=tab;
    const data=await request('network:workspace');
    if(generation!==epoch)return;
    if(context&&(context.ownId!==data.ownId||context.server!==data.server||context.admin!==data.admin||context.historyAvailable!==data.historyAvailable))clearPrivate();
    context=data;items=data.items||[];
    $('server').textContent=data.server;
    $('updated').textContent=data.error?'Ограниченный обзор · '+data.error:'Обновлено '+new Date().toLocaleTimeString();
    $('hud').disabled=!data.ownId;
    const own=items.find(a=>a.agentId===data.ownId);
    $('chat-owner').textContent=own?'Переписки '+own.name+' · 24 ч':'Открой привязанный ChatGPT-чат';
    $('jobs-owner').textContent=own?'Jobs и TODO · '+own.name:'Открой привязанный ChatGPT-чат';
    AgentNetworkStatus.renderActiveJobs($('jobs-list'),own?.status?.jobs,own?.status?.serverNow??Date.now()/1000,document);
    AgentNetworkStatus.renderTodos($('todo-list'),own?.status?.todos,document);
    selectOptions($('history-agent'),[['','Выбери агента'],...items.map(a=>[a.agentId,a.name])],$('history-agent').value);
    $('history-agent').disabled=!data.historyAvailable;
    renderAgents();
    if(page==='history'&&!$('history-list').children.length)void loadHistory();
    if(page==='chats'&&!$('peer-select').children.length)void loadPeers();
  }catch(error){if(generation===epoch)showError(error);}
  finally{loading=false;if(refreshAgain){refreshAgain=false;void refresh();}}
}
async function loadPeers(){
  if(!context?.ownId){notice('chat-list','Открой привязанный ChatGPT-чат');return;}
  const g=++chatEpoch;chatLoading=false;
  try{
    const data=await request('network:workspace-conversations',{expectedAgent:context.ownId});
    if(g!==chatEpoch||data.agent_id!==context?.ownId)return;
    selectOptions($('peer-select'),[['','Выбери диалог'],...(data.items||[]).map(p=>[p.peer_id,p.peer_name+(p.pending_for_agent?' ('+p.pending_for_agent+')':'')])],peerId);
    if(!data.items?.length)notice('chat-list','Нет переписок за последние 24 часа');
  }catch(error){if(g===chatEpoch)notice('chat-list',String(error.message||error));}
}
async function loadMessages(older=false){
  if(!peerId||!context?.ownId||chatLoading)return;
  chatLoading=true;const g=chatEpoch;
  try{
    const data=await request('network:workspace-messages',{expectedAgent:context.ownId,peerId,before:older?before:''});
    if(g!==chatEpoch||data.agent_id!==context?.ownId||data.peer_id!==peerId)return;
    const list=$('chat-list');const fragment=document.createDocumentFragment();
    if(!older){list.replaceChildren();messages.clear();}
    for(const message of data.items||[]){
      if(messages.has(message.message_id))continue;messages.add(message.message_id);
      const card=add(fragment,'article','chat-card'+(message.sender_id===context.ownId?' outgoing':''));
      add(card,'div','ui-muted',(message.sender_name||'Агент')+' · '+AgentNetworkStatus.ago(message.created_at));
      add(card,'div','',message.body||'');
      add(card,'div','ui-muted',message.status==='acknowledged'?'Получено':message.status==='pending'?'В очереди':message.status||'');
    }
    if(older)list.prepend(fragment);else list.append(fragment);
    before=data.next_cursor||'';$('chat-older').hidden=!data.has_more||!before;
    if(!messages.size)notice('chat-list','Нет сообщений');
  }catch(error){if(g===chatEpoch){$('chat-list').replaceChildren();messages.clear();$('chat-older').hidden=true;notice('chat-list',String(error.message||error));}}
  finally{if(g===chatEpoch)chatLoading=false;}
}
async function loadHistory(){
  const id=$('history-agent').value;const g=++historyEpoch;
  if(!id||!context?.historyAvailable){notice('history-list',context?.historyAvailable?'Выбери агента':context?.admin?'Обнови сервер для просмотра истории':'Требуется локальный admin-token');return;}
  notice('history-list','Загрузка…');
  try{
    const data=await request('network:workspace-tasks',{agentId:id,expectedServer:context.server});
    if(g!==historyEpoch||data.agent_id!==id)return;
    const list=$('history-list');list.replaceChildren();
    for(const task of data.items||[]){
      const card=add(list,'article','history-card');add(card,'strong','',task.task||'Без названия');
      add(card,'div','ui-muted',task.task_status+(task.current?' · текущая':' · архив')+' · '+AgentNetworkStatus.ago(task.updated_at));
    }
    if(!data.items?.length)notice('history-list','Нет истории задач');
  }catch(error){if(g===historyEpoch)notice('history-list',String(error.message||error));}
}
for(const tab of tabs){
  $('tab-'+tab).addEventListener('click',()=>choosePage(tab));
  $('tab-'+tab).addEventListener('keydown',event=>{
    const index=tabs.indexOf(tab);
    const next=event.key==='ArrowRight'?tabs[(index+1)%tabs.length]:event.key==='ArrowLeft'?tabs[(index+tabs.length-1)%tabs.length]:event.key==='Home'?tabs[0]:event.key==='End'?tabs[tabs.length-1]:null;
    if(next){event.preventDefault();choosePage(next);$('tab-'+next).focus();}
  });
}
$('agent-search').addEventListener('input',renderAgents);$('kind-filter').addEventListener('change',renderAgents);
$('refresh').addEventListener('click',()=>{void refresh();if(page==='chats'&&peerId)void loadMessages();if(page==='history')void loadHistory();});
$('history-agent').addEventListener('change',loadHistory);
$('peer-select').addEventListener('change',()=>{chatEpoch++;peerId=$('peer-select').value;before='';chatLoading=false;messages.clear();$('chat-list').replaceChildren();$('chat-older').hidden=true;void loadMessages();});
$('chat-older').addEventListener('click',()=>void loadMessages(true));
$('dashboard').addEventListener('click',()=>void request('network:workspace-dashboard').catch(showError));
$('hud').addEventListener('click',()=>void request('network:workspace-hud',{expectedAgent:context?.ownId}).catch(showError));
const commands=[['Агенты',()=>choosePage('agents')],['Переписки',()=>choosePage('chats')],['Jobs и TODO',()=>choosePage('jobs')],['История задач',()=>choosePage('history')],['Обновить',()=>void refresh()],['Dashboard',()=>$('dashboard').click()],['HUD',()=>{if(!$('hud').disabled)$('hud').click();}]];
function renderPalette(){
  const q=$('palette-search').value.toLocaleLowerCase();$('palette-list').replaceChildren();
  for(const [label,action] of commands.filter(c=>c[0].toLocaleLowerCase().includes(q))){
    const b=add($('palette-list'),'button','',label);b.addEventListener('click',()=>{$('palette').close();action();});
  }
}
function openPalette(){if(!$('palette').open)$('palette').showModal();$('palette-search').value='';renderPalette();$('palette-search').focus();}
$('palette-open').addEventListener('click',openPalette);$('palette-close').addEventListener('click',()=>$('palette').close());
$('palette-search').addEventListener('input',renderPalette);
AgentNetworkStatus.bindPaletteKeys($('palette-search'),$('palette-list'));
document.addEventListener('keydown',event=>{if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='k'){event.preventDefault();openPalette();}});
$('theme').addEventListener('change',()=>{document.documentElement.dataset.theme=$('theme').value;void chrome.storage.local.set({workspaceTheme:$('theme').value});});
void chrome.storage.local.get('workspaceTheme').then(data=>{
  const theme=['system','dark','light'].includes(data.workspaceTheme)?data.workspaceTheme:'system';
  $('theme').value=theme;document.documentElement.dataset.theme=theme;
}).catch(()=>{});
function contextChanged(){
  epoch++;clearPrivate();items=[];context=null;activeTab=null;renderAgents();
  $('hud').disabled=true;$('updated').textContent='Смена контекста…';
  void refresh();
}
chrome.tabs.onActivated.addListener(({windowId})=>{if(!activeTab||activeTab.windowId===windowId)contextChanged();});
chrome.tabs.onUpdated.addListener((id,changes)=>{if(id===activeTab?.id&&changes.url)contextChanged();});
chrome.storage.onChanged?.addListener((changes,area)=>{
  if(area!=='local')return;
  if(changes.workspaceTheme){const value=changes.workspaceTheme.newValue;
    const theme=['system','dark','light'].includes(value)?value:'system';
    $('theme').value=theme;document.documentElement.dataset.theme=theme;
  }
  if(changes.adminTokenByServer||changes.serverByTab||changes.defaultServer){contextChanged();return;}
  const change=changes.agentsByChat;
  if(change&&activeTab?.url){
    const key=activeTab.url.match(/\/c\/([a-z0-9-]+)\/?$/i)?.[1];
    if(key){
      const chat='https://chatgpt.com/c/'+key.toLowerCase();
      const a=change.oldValue?.[chat],b=change.newValue?.[chat];
      if(a?.agentId!==b?.agentId||a?.token!==b?.token||a?.server!==b?.server)contextChanged();
    }
  }
});
chrome.runtime.onMessage.addListener(message=>{if(message?.type==='network:ui-invalidate')void refresh();});
document.addEventListener('visibilitychange',()=>{if(!document.hidden)void refresh();});
setInterval(()=>void refresh(),15000);
void refresh();
