const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const AgentNetworkStatus = require('../extension/agent-status.js');
const AgentNetworkTheme = require('../extension/ui-theme.js');

const chatA = 'https://chatgpt.com/c/aaa';
const chatB = 'https://chatgpt.com/c/bbb';
function createWorker({onHistoryResponse,onStatusResponse,admin=false,legacy=false,ui=false}={}) {
  let onMessage, requests=0;
  const badgeUpdates=[],uiHints=[],tabMessages=[];
  let onStorageChanged;
  const data={agentsByChat:{
    [chatA]:{name:'alpha',agentId:'agent-A',role:'coder',active:true,
        token:'AGENT_SECRET',server:'http://127.0.0.1:8787',chatUrl:chatA,ownerTabId:10},
    [chatB]:{name:'beta',agentId:'agent-B',role:'reviewer',active:true,
        token:'SECOND_SECRET',server:'http://127.0.0.1:8787',chatUrl:chatB,ownerTabId:20}
  }};
  if(admin)data.adminTokenByServer={'http://127.0.0.1:8787':'FIXTURE_ADMIN_SECRET'};
  const pages = {
    10:{id:10,url:chatA},
    20:{id:20,url:chatB}
  };
  const hook={addListener(fn){if(fn){} }};
  const snapshot={
    agents:[
      {agent_id:'agent-A',name:'alpha',role:'coder',pending_messages:2,
       task_status:'working',last_mcp_activity:100},
      {agent_id:'agent-B',name:'beta',role:'reviewer',pending_messages:9},
    ],
    channels:[{agent_id:'agent-A',connected:1,state:'idle',last_seen:100}],
    edges:[{source:'agent-A',target:'agent-B',recent_count:3,
            pending_count:0,last_message_at:88}],
    recent:[{
      sender_id:'agent-A',recipient_id:'agent-B',sender_name:'alpha',recipient_name:'beta',
      created_at:88,status:'acknowledged',body:'SECRET_MESSAGE_BODY'
    }],
    server:{now:105},
  };
  const chrome={
    webRequest:{onBeforeRequest:hook,onCompleted:hook,onErrorOccurred:hook},
    alarms:{create(){},onAlarm:hook},
    runtime:{getURL(name){return 'chrome-extension://fixture/'+name},onStartup:hook,onInstalled:hook,onMessage:{addListener(fn){onMessage=fn;}}},
    tabs:{
      onRemoved:hook,onUpdated:hook,
      async get(id){return pages[id]},
      async query(){return Object.values(pages)},
      async sendMessage(id,message){tabMessages.push({id,message});return {state:'idle',network:'idle',activeRequests:0}},
      async create(){},
    },
    scripting:{async executeScript(){}},
    storage:{onChanged:{addListener(fn){onStorageChanged=fn;}},local:{
      async setAccessLevel(){},
      async get(keys) {
        if(Array.isArray(keys)) return Object.fromEntries(keys.filter(key=>key in data).map(key=>[key,data[key]]));
        return {[keys]:structuredClone(data[keys])};
      },
      async set(update){
        const changes=Object.fromEntries(Object.entries(update).map(([key,newValue])=>[key,{oldValue:data[key],newValue}]));
        Object.assign(data,structuredClone(update));onStorageChanged?.(changes,'local');
      },
      async remove(key){delete data[key];}
    }}
  };
  if(ui){
    chrome.action={async setBadgeText(v){badgeUpdates.push(v)},async setBadgeBackgroundColor(){},async setTitle(v){badgeUpdates.push(v)}};
    chrome.runtime.sendMessage=async msg=>{uiHints.push(msg);};
  }
  const context=vm.createContext({
    chrome,URL,console,AgentNetworkStatus,AgentNetworkTheme,
    WebSocket:class {static OPEN=1},
    AgentNetworkTraffic:{
      TrafficTracker:class{started(){} finished(){} clear(){} snapshot(){return {phase:'idle',activeRequests:0}}},
      combineState(dom){return {state:dom}}
    },
    importScripts(){},
    fetch:async (url,options)=>{
      requests++;
      const parsed=new URL(url);
      if(parsed.pathname.startsWith('/api/v1/admin/')){
        assert.equal(options.headers['X-Agent-Network-Admin-Token'],'FIXTURE_ADMIN_SECRET');
        if(parsed.pathname==='/api/v1/admin/ui-overview'){
          if(legacy)return {ok:false,status:404,async json(){return {detail:'Not Found'}}};
          return {ok:true,async json(){return {items:[
            {agent_id:'agent-A',name:'alpha',role:'coder',kind:'chatgpt',teams:[],task:'Develop',task_status:'working',todo_done:1,todo_total:2,running_jobs:1,chat_url:chatA},
            {agent_id:'agent-B',name:'beta',role:'reviewer',kind:'codex',teams:[],task:'Review',task_status:'blocked',todo_done:2,todo_total:3,running_jobs:0},
          ]}}};
        }
        if(parsed.pathname==='/api/v1/admin/agents')return {ok:true,async json(){return {items:[
          {agent_id:'agent-A',name:'alpha',role:'coder',kind:'chatgpt',teams:[]},
          {agent_id:'agent-B',name:'beta',role:'reviewer',kind:'codex',teams:[]},
        ]}}};
        if(parsed.pathname==='/api/v1/admin/ui-tasks/agent-B')return {ok:true,async json(){return {agent_id:'agent-B',items:[{task:'Review',task_status:'blocked'}]}}};
        throw Error('Unexpected admin request');
      }
      const id=options.headers['X-Agent-Id'];
      assert.equal(options.headers['X-Agent-Token'],
        id==='agent-A'?'AGENT_SECRET':'SECOND_SECRET');
      assert.ok(parsed.pathname.startsWith('/api/v1/agents/'));
      if (parsed.pathname === '/api/v1/agents/conversations') return {
        ok:true,async json(){return {
          agent_id:id,items:[{
            peer_id:id==='agent-A'?'agent-B':'agent-A',
            peer_name:id==='agent-A'?'beta':'alpha',
            message_count:2,pending_for_agent:1
          }]
        }}
      };
      if (parsed.pathname.startsWith('/api/v1/agents/conversations/')) {
        const peer=parsed.pathname.split('/')[5];
        if(peer !== (id==='agent-A'?'agent-B':'agent-A'))
          return {ok:false,status:404,async json(){return {detail:'Conversation not found'}}};
        return {ok:true,async json(){
          if(onHistoryResponse)await onHistoryResponse(data);
          return {
          agent_id:id,peer_id:peer,items:[{
            message_id:'m1',sender_id:id,recipient_id:peer,
            sender_name:id==='agent-A'?'alpha':'beta',
            body:'SCOPED_PRIVATE_CHAT',created_at:100,status:'pending'
          }],has_more:false,next_cursor:null
        }}};
      }
      assert.equal(parsed.pathname,'/api/v1/agents/hud');
      const agent=snapshot.agents.find(a=>a.agent_id===id);
      const others=snapshot.agents.filter(a=>a.agent_id!==id)
        .map(a=>({agent_id:a.agent_id,name:a.name}));
      const view={
        ...snapshot,agents:[agent,...others],
        channels:snapshot.channels.filter(c=>c.agent_id===id),
        edges:snapshot.edges.filter(e=>e.source===id||e.target===id),
        recent:snapshot.recent.filter(m=>m.sender_id===id||m.recipient_id===id)
      };
      return {ok:true,async json(){if(onStatusResponse)await onStatusResponse(pages,data);return view}};
    },
    AbortSignal, Date, Promise, setInterval(){return 1}, clearInterval(){},
  });
  const code=fs.readFileSync(path.join(__dirname,'../extension/background.js'),'utf8');
  vm.runInContext(code,context);
  async function request(message, sender) {
    return new Promise(resolve=>onMessage(message,sender,resolve));
  }
  return {request,data,pages,context,badgeUpdates,uiHints,tabMessages,get requests(){return requests}};
}

test('per-tab HUD gets only own metadata, not agent credentials or message bodies',async()=>{
  const bg=createWorker();
  const a=await bg.request({type:'network:hud-status',tabId:20},{
    tab:{id:10,url:chatA},frameId:0
  });
  assert.equal(a.ok,true);
  assert.equal(a.visible,true);
  assert.equal(a.agentId,'agent-A');
  assert.equal(a.name,'alpha');
  assert.equal(a.status.pending,2);
  assert.equal(a.status.sent24h,3);
  assert.equal(a.status.lastOutbound.peer,'beta');
  const response=JSON.stringify(a);
  assert.equal(response.includes('AGENT_SECRET'),false);
  assert.equal(response.includes('SECOND_SECRET'),false);
  assert.equal(response.includes('SECRET_MESSAGE_BODY'),false);
  assert.equal(response.includes('agent-B'),false);
});

test('wrong frames, unbound tabs and changed conversations cannot inspect HUD',async()=>{
  const bg=createWorker();
  for(const sender of [
    {tab:{id:10,url:chatA},frameId:1},
    {tab:{id:404,url:chatA},frameId:0},
    {tab:{id:10,url:'https://chatgpt.com/c/different'},frameId:0},
    {tab:{id:10,url:'https://malicious.example/c/aaa'},frameId:0},
    {},
  ]) {
    const result=await bg.request({type:'network:hud-status',tabId:20},sender);
    assert.equal(result.ok,true);
    assert.equal(result.visible,false);
  }
  assert.equal(bg.requests,0,'invalid tabs must not trigger server requests');
});

test('different agents fetch separate scoped views and cache repeated calls',async()=>{
  const bg=createWorker();
  const a=await bg.request({type:'network:hud-status'},{tab:{id:10,url:chatA},frameId:0});
  const b=await bg.request({type:'network:hud-status'},{tab:{id:20,url:chatB},frameId:0});
  assert.equal(bg.requests,2);
  const a2=await bg.request({type:'network:hud-status'},{tab:{id:10,url:chatA},frameId:0});
  assert.equal(bg.requests,2);
  assert.equal(a2.status.name,'alpha');
  assert.equal(a.status.name,'alpha');
  assert.equal(b.status.name,'beta');
  assert.equal(b.status.pending,9);
});

test('HUD conversation requests use ONLY the sender-tab identity, never a requested agent ID',async()=>{
  const bg=createWorker();
  const sender={tab:{id:10,url:chatA},frameId:0};
  const list=await bg.request({type:'network:hud-conversations',tabId:20,agentId:'agent-B'},sender);
  assert.equal(list.ok,true);
  assert.equal(list.agent_id,'agent-A');
  assert.deepEqual(Array.from(list.items.map(x=>x.peer_id)),['agent-B']);
  const history=await bg.request({type:'network:hud-messages',peerId:'agent-B',
                                  agentId:'agent-B',tabId:20,limit:30},sender);
  assert.equal(history.ok,true);
  assert.equal(history.agent_id,'agent-A');
  assert.equal(history.items[0].body,'SCOPED_PRIVATE_CHAT');
  assert.equal(JSON.stringify(history).includes('AGENT_SECRET'),false);
});

test('HUD chat requests reject unbound frames, unrelated peers and invalid cursors',async()=>{
  const bg=createWorker();
  const initial=bg.requests;
  for(const sender of [
    {tab:{id:10,url:chatA},frameId:1},
    {tab:{id:404,url:chatA},frameId:0},
    {tab:{id:10,url:chatB},frameId:0},
    {tab:{id:10,url:'https://evil.example/c/aaa'},frameId:0},
  ]) {
    const out=await bg.request({type:'network:hud-conversations'},sender);
    assert.equal(out.ok,false);
  }
  assert.equal(bg.requests,initial);
  const sender={tab:{id:10,url:chatA},frameId:0};
  for(const message of [
    {type:'network:hud-messages',peerId:'../admin'},
    {type:'network:hud-messages',peerId:'agent-B',before:'?x=evil'},
    {type:'network:hud-messages',peerId:'agent-B',limit:51},
  ]) {
    const out=await bg.request(message,sender);
    assert.equal(out.ok,false);
  }
  assert.equal(bg.requests,initial);
  const other=await bg.request({type:'network:hud-messages',peerId:'agent-C'},sender);
  assert.equal(other.ok,false);
  assert.match(other.error,/Conversation not found/);
  bg.pages[10].url=chatB;
  const stale=await bg.request({type:'network:hud-messages',peerId:'agent-B'},sender);
  assert.equal(stale.ok,false);
  assert.match(stale.error,/tab has changed/);
});

test('history fetched under a replaced credential is not returned to the HUD',async()=>{
  const bg=createWorker({onHistoryResponse(data){
    data.agentsByChat[chatA].token='ROTATED_SECRET';
  }});
  const result=await bg.request({type:'network:hud-messages',peerId:'agent-B'},
    {tab:{id:10,url:chatA},frameId:0});
  assert.equal(result.ok,false);
  assert.match(result.error,/credentials were replaced/);
  assert.equal(JSON.stringify(result).includes('SCOPED_PRIVATE_CHAT'),false);
});


test('V2 workspace is extension-page only and uses the current scoped chat',async()=>{
  const bg=createWorker();
  const panel={url:'chrome-extension://fixture/sidepanel.html'};
  const page={tab:{id:10,url:chatA},frameId:0,url:chatA};
  for(const sender of [page,{url:'chrome-extension://fixture/popup.html'},{}]){
    const denied=await bg.request({type:'network:workspace',tabId:10},sender);
    assert.equal(denied.ok,false);
  }
  const overview=await bg.request({type:'network:workspace',tabId:10},panel);
  assert.equal(overview.ok,true,overview.error);
  assert.equal(overview.admin,false);
  assert.equal(overview.ownId,'agent-A');
  assert.equal(overview.items.find(a=>a.agentId==='agent-A').status.pending,2);
  assert.equal(overview.items.find(a=>a.agentId==='agent-B').status,undefined);
  assert.equal(JSON.stringify(overview).includes('AGENT_SECRET'),false);
  const wrong=await bg.request({type:'network:workspace-messages',tabId:10,expectedAgent:'agent-B',peerId:'agent-B'},panel);
  assert.equal(wrong.ok,false);
  const list=await bg.request({type:'network:workspace-conversations',tabId:10,expectedAgent:'agent-A'},panel);
  assert.equal(list.ok,true,list.error);
  const history=await bg.request({type:'network:workspace-messages',tabId:10,expectedAgent:'agent-A',peerId:'agent-B'},panel);
  assert.equal(history.ok,true,history.error);
  assert.equal(history.agent_id,'agent-A');
  const tasks=await bg.request({type:'network:workspace-tasks',tabId:10,agentId:'agent-A',expectedServer:'http://127.0.0.1:8787'},panel);
  assert.equal(tasks.ok,false);
});


test('V2 workspace admin catalogue has no credentials and supports older server fallback',async()=>{
  const panel={url:'chrome-extension://fixture/sidepanel.html'};
  for(const legacy of [false,true]){
    const bg=createWorker({admin:true,legacy});
    const result=await bg.request({type:'network:workspace',tabId:10},panel);
    assert.equal(result.ok,true,result.error);
    assert.equal(result.admin,true);
    assert.equal(result.historyAvailable,!legacy);
    const beta=result.items.find(a=>a.agentId==='agent-B');
    assert.equal(beta.kind,'codex');
    assert.equal(beta.local,undefined);
    assert.equal(beta.chatUrl,null);
    assert.equal(JSON.stringify(result).includes('FIXTURE_ADMIN_SECRET'),false);
    assert.equal(JSON.stringify(result).includes('SECOND_SECRET'),false);
    if(!legacy){
      assert.equal(beta.status.task,'Review');
      const history=await bg.request({type:'network:workspace-tasks',tabId:10,agentId:'agent-B',expectedServer:'http://127.0.0.1:8787'},panel);
      assert.equal(history.ok,true,history.error);
      assert.equal(history.items[0].task,'Review');
    }
  }
});

test('V2 badge is tab-scoped, clears unbound navigation and does not apply stale snapshots',async()=>{
  const bg=createWorker({ui:true});
  await vm.runInContext('updateBadge(10)',bg.context);
  assert.ok(bg.badgeUpdates.some(x=>x.tabId===10&&x.text==='2'));
  assert.equal(bg.badgeUpdates.some(x=>x.tabId===20),false);
  bg.pages[10].url='https://example.org/';
  await vm.runInContext('updateBadge(10)',bg.context);
  assert.equal(bg.badgeUpdates.filter(x=>'text' in x).at(-1).text,'');
  const moved=createWorker({ui:true,onStatusResponse:async pages=>{pages[10].url='https://example.org/';}});
  await vm.runInContext('updateBadge(10)',moved.context);
  assert.equal(moved.badgeUpdates.length,0);
  vm.runInContext('uiHint(10)',bg.context);
  assert.deepEqual(JSON.parse(JSON.stringify(bg.uiHints.at(-1))),{type:'network:ui-invalidate',tabId:10});
});


test('HUD theme bridge reads/writes only workspaceTheme and validates sender and value',async()=>{
  const bg=createWorker({admin:true});
  const sender={tab:{id:10,url:chatA},frameId:0,url:chatA};
  const get=()=>bg.request({type:'network:hud-theme-get',agentId:'agent-A'},sender);
  assert.equal((await get()).theme,'dark');
  assert.equal((await bg.request({type:'network:hud-theme-set',agentId:'agent-A',theme:'light'},sender)).ok,true);
  assert.equal(bg.data.workspaceTheme,'light');
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(bg.tabMessages.filter(x=>x.message?.type==='network:theme-changed').map(x=>x.id).sort(),[10,20]);
  assert.equal((await get()).theme,'light');
  for(const [who,agentId,theme] of [[sender,'agent-B','dark'],[{...sender,frameId:1},'agent-A','dark'],[sender,'agent-A','invalid'],[{},'agent-A','dark']]){
    assert.equal((await bg.request({type:'network:hud-theme-set',agentId,theme},who)).ok,false);
  }
  assert.equal(bg.data.workspaceTheme,'light');
  bg.data['agentNetworkHud:agent-A']={mode:'full',x:1,y:2,theme:'system'};
  const prefs=await bg.request({type:'network:hud-preferences-get',agentId:'agent-A'},sender);
  assert.equal(prefs.pref.mode,'full');
  assert.equal(Object.hasOwn(prefs.pref,'theme'),false);
  await bg.request({type:'network:hud-preferences-set',agentId:'agent-A',pref:{mode:'full',x:1,y:2,theme:'dark'}},sender);
  assert.equal(bg.data.workspaceTheme,'light');
  assert.equal(Object.hasOwn(bg.data['agentNetworkHud:agent-A'],'theme'),false);
  assert.equal(JSON.stringify(await get()).includes('FIXTURE_ADMIN_SECRET'),false);
});


test('HUD visibility opt-in restores only the original bound chat, agent and server',async()=>{
  const bg=createWorker();
  const sender={tab:{id:10,url:chatA},frameId:0,url:chatA};
  const other={tab:{id:20,url:chatB},frameId:0,url:chatB};
  const restore=who=>bg.request({type:'network:hud-restore'},who);
  const save=(visible,who=sender,agentId='agent-A')=>bg.request({type:'network:hud-visibility-set',agentId,visible},who);
  assert.equal((await restore(sender)).visible,false);
  assert.equal((await save(true)).ok,true);
  const result=await restore(sender);
  assert.equal(result.visible,true);
  assert.equal(result.agentId,'agent-A');
  assert.equal(result.chatUrl,chatA);
  assert.equal(JSON.stringify(result).includes('SECRET'),false);
  assert.equal((await restore(other)).visible,false);
  assert.equal((await restore({...sender,frameId:1})).visible,false);
  assert.equal((await save(true,other)).ok,false);
  assert.equal((await save('true')).ok,false);
  assert.equal((await save(false)).ok,true);
  assert.equal((await restore(sender)).visible,false);
  await save(true);
  bg.data.agentsByChat[chatA].server='https://example.test';
  assert.equal((await restore(sender)).visible,false);
  bg.data.agentsByChat[chatA].server='http://127.0.0.1:8787';
  bg.pages[10].url=chatB;
  assert.equal((await restore(sender)).visible,false);
  bg.pages[10].url=chatA;
  delete bg.data.agentsByChat[chatA];
  assert.equal((await restore(sender)).visible,false);
});

test('visibility writes are serialized and independent from layout persistence',async()=>{
  const bg=createWorker();
  const sender={tab:{id:10,url:chatA},frameId:0,url:chatA};
  const request=(type,extra={})=>bg.request({type,agentId:'agent-A',...extra},sender);
  const a=request('network:hud-visibility-set',{visible:true});
  const b=request('network:hud-visibility-set',{visible:false});
  await request('network:hud-preferences-set',{pref:{mode:'collapsed',x:1,y:2}});
  await Promise.all([a,b]);
  assert.equal((await request('network:hud-restore')).visible,false);
  assert.equal((await request('network:hud-preferences-get')).pref.mode,'collapsed');
  assert.equal(bg.data['agentNetworkHudVisibility:agent-A'].visible,false);
});
