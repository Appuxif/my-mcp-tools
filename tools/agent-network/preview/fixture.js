/* Synthetic data only. Never load this fixture inside an installed extension. */
(()=>{
  if(location.protocol!=='file:'||globalThis.chrome?.runtime?.id)
    throw Error('The preview must run in an isolated local file page');
  const now=Date.now()/1000;
  const chatUrl='https://chatgpt.com/c/preview-0001';
  const team={team_id:'demo-team',name:'Development'};
  let entry={agentId:'demo-dev',name:'MCP-Dev',role:'Developer',purpose:'Разработка Agent Network',
    description:'Python, JavaScript, Chrome',active:true,chatUrl,bootstrapDone:true,teams:[team]};
  const todos=[
    {id:'1',title:'Новая информационная иерархия',description:'Popup и компактный HUD',done:true},
    {id:'2',title:'Единая модель статусов',done:true},
    {id:'3',title:'Рабочая панель и навигация',done:true},
    {id:'4',title:'Регрессионные тесты',done:false},
    {id:'5',title:'Независимое ревью',done:false},
  ];
  const jobs=[{name:'UI/UX V2 · regression',status:'running',createdAt:now-134,timeoutKnown:true,timeoutSeconds:360,deadlineAt:now+226,
    steps:[{position:1,name:'Python',status:'succeeded'},{position:2,name:'JavaScript',status:'running'},{position:3,name:'Visual smoke',status:'queued'},{position:4,name:'Review',status:'queued'}]},
    {name:'Baseline verification',status:'succeeded',createdAt:now-900,finishedAt:now-850,timeoutKnown:true,timeoutSeconds:120,deadlineAt:now-780,
     steps:[{position:1,name:'Unit tests',status:'succeeded'},{position:2,name:'Diff check',status:'succeeded'}]}];
  const own={name:'MCP-Dev',role:'Developer',task:'Agent Network UI/UX V2',taskStatus:'working',todos,jobs,
    pending:2,sent24h:14,lastMcp:now-8,lastWake:now-110,lastOutbound:{peer:'MCP-Reviewer',time:now-110,status:'acknowledged'},
    lastInbound:{peer:'MCP-Reviewer',time:now-32,status:'pending'},adapter:{state:'idle'},serverNow:now};
  const agents=[
    {agentId:'demo-review',name:'MCP-Reviewer',kind:'codex',role:'Reviewer',teams:[team],taskKnown:true,runningJobs:1,status:{task:'Independent UI review',taskStatus:'working',runningJobs:1,todoProgress:{done:2,total:4}}},
    {agentId:'demo-game',name:'Chopper-Developer',kind:'codex',role:'Game developer',teams:[{team_id:'game',name:'Forest Chopper'}],taskKnown:true,runningJobs:0,status:{task:'GPU optimization',taskStatus:'blocked',todoProgress:{done:3,total:6}}},
    {agentId:'demo-ops',name:'Operator',kind:'telegram',role:'Human operator',teams:[team],taskKnown:true,runningJobs:0,status:{task:'',taskStatus:'idle'}},
  ];
  const peers=[{peer_id:'demo-review',peer_name:'MCP-Reviewer',pending_for_agent:2,message_count:4},{peer_id:'demo-group',peer_name:'Development · group',pending_for_agent:0,message_count:3}];
  const history=[{message_id:'demo-1',sender_id:'demo-dev',sender_name:'MCP-Dev',created_at:now-180,status:'acknowledged',body:'Первый вариант интерфейса готов. Проверяю состояния и регрессии.'},
    {message_id:'demo-2',sender_id:'demo-review',sender_name:'MCP-Reviewer',created_at:now-90,status:'pending',body:'Проверь управление клавиатурой, размеры окна и сохранение положения.'},
    {message_id:'demo-3',sender_id:'demo-dev',sender_name:'MCP-Dev',created_at:now-45,status:'pending',body:'Добавляю проверки. Все данные здесь синтетические.'}];
  // Persist synthetic layout and visibility only inside the isolated preview tab.
  const savedKey='agent-network-preview-hud';
  const saved=JSON.parse(sessionStorage.getItem(savedKey)||'{}');
  const prefs=saved.prefs||{},listeners=[];
  const persist=()=>sessionStorage.setItem(savedKey,JSON.stringify(saved));
  const hook=()=>({addListener(){}});
  const local=location.href;
  const status=()=>({server:'http://127.0.0.1:8787',entry,connected:!!entry?.active,
    ui:{state:'idle',network:'idle',activeRequests:0},chatSession:{user:18,assistant:17,total:35,startedAt:Date.now()-3600000,late:false}});
  const emit=msg=>{for(const fn of listeners)fn(msg,{},()=>{});};
  const runtime={
    getURL(name){return new URL(name,document.baseURI).href;},
    onMessage:{addListener(fn){listeners.push(fn);}},
    async sendMessage(msg){
      let result;
      switch(msg.type){
        case 'network:status':result=status();break;
        case 'network:jobs':result={jobs,todos,serverNow:now,status:own};break;
        case 'network:available-agents':result={items:entry?agents:[{...entry,agentId:'demo-dev',kind:'chatgpt',name:'MCP-Dev',role:'Developer'},...agents],synced:true};break;
        case 'network:admin-status':result={configured:true,teams:[team],agentTeams:[team]};break;
        case 'network:schedule-get':result={schedule:{enabled:false,intervalMinutes:15,text:''}};break;
        case 'network:hud-theme-get':result={theme:storage.workspaceTheme||'dark'};break;
        case 'network:hud-theme-set':await mock.storage.local.set({workspaceTheme:msg.theme});result={theme:msg.theme};break;
        case 'network:hud-preferences-get':result={pref:prefs[msg.agentId]||{}};break;
        case 'network:hud-preferences-set':prefs[msg.agentId]=structuredClone(msg.pref);saved.prefs=prefs;persist();result={saved:true};break;
        case 'network:hud-restore':result=saved.visible===true
          ? {visible:true,agentId:'demo-dev',name:'MCP-Dev',role:'Developer',chatUrl:local}
          : {visible:false};break;
        case 'network:hud-visibility-set':saved.visible=msg.visible;persist();result={saved:true};break;
        case 'network:hud-status':result={visible:true,agentId:'demo-dev',name:'MCP-Dev',role:'Developer',chatUrl:local,active:true,connected:true,ui:'idle',updatedAt:Date.now(),status:own,chatSession:status().chatSession};break;
        case 'network:workspace':result={server:status().server,admin:true,historyAvailable:true,ownId:'demo-dev',
          items:[{agentId:'demo-dev',name:'MCP-Dev',role:'Developer',kind:'chatgpt',teams:[team],chatUrl,local:true,active:true,connected:true,ui:'idle',taskKnown:true,runningJobs:1,status:own},...agents]};break;
        case 'network:workspace-conversations':case 'network:hud-conversations':result={agent_id:'demo-dev',items:peers};break;
        case 'network:workspace-messages':case 'network:hud-messages':result={agent_id:'demo-dev',peer_id:msg.peerId,items:history,has_more:false,next_cursor:null};break;
        case 'network:workspace-tasks':result={agent_id:msg.agentId,items:[{task:'Agent Network UI/UX V2',task_status:'working',current:true,updated_at:now-10},{task:'Runtime migration',task_status:'done',current:false,updated_at:now-3600}]};break;
        case 'network:stop':if(entry)entry.active=false;result={stopped:true};break;
        case 'network:start':if(entry)entry.active=true;result={created:false};break;
        case 'network:copy-bootstrap':result={text:'Демонстрационные инструкции. Токен отсутствует.'};break;
        case 'network:workspace-hud':case 'network:show-hud':
          saved.visible=true;persist();location.href=new URL('../preview/generated/c/hud.html',document.baseURI).href;result={visible:true};break;
        case 'queue:status':result={queue:{enabled:false,items:[]},url:chatUrl,canEnable:false};break;
        default:result={demo:true,reason:'Демонстрационный режим. Операция не выполнялась.'};
      }
      return {ok:true,...result};
    }
  };
  // Capture the closed root for isolated visual smoke tests, without changing
  // the production component or opening the shadow root to the page.
  const attach=Element.prototype.attachShadow;
  Element.prototype.attachShadow=function(options){
    const root=attach.call(this,options);
    if(this.id==='agent-network-hud')globalThis.previewHudRoot=root;
    return root;
  };
  const storage={},storageListeners=[];
  const mock={
    runtime,tabs:{async query(){return [{id:1,windowId:1,url:chatUrl}]},onActivated:hook(),onUpdated:hook(),async create(){}},
    storage:{local:{async get(key){return {[key]:storage[key]};},async set(value){const changes={};for(const [key,newValue] of Object.entries(value))changes[key]={oldValue:storage[key],newValue};Object.assign(storage,value);for(const fn of storageListeners)fn(changes,'local');if('workspaceTheme' in value)emit({type:'network:theme-changed'});}},onChanged:{addListener(fn){storageListeners.push(fn);}}},
    permissions:{async contains(){return true;},async request(){return true;}},
    sidePanel:{async open(){location.href=new URL('../preview/generated/sidepanel.html',document.baseURI).href;}}
  };
  Object.assign(globalThis.chrome||{},mock);
  if(!globalThis.chrome)globalThis.chrome=mock;
  globalThis.previewHudHasChoice=Object.hasOwn(saved,'visible');
  globalThis.previewReveal=()=>emit({type:'network:hud-show',agentId:'demo-dev',name:'MCP-Dev',role:'Developer',chatUrl:local});
})();
