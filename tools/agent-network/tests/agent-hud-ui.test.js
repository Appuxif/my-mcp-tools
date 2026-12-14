const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const AgentNetworkStatus = require('../extension/agent-status.js');
const AgentNetworkTheme = require('../extension/ui-theme.js');

const script = fs.readFileSync(path.join(__dirname,'../extension/agent-hud.js'),'utf8');

function createPage(registered=true, {delayInitialStatus=false,delayRestore=false,initialPreferences={},readyState="complete"}={}) {
  const chatUrl='https://chatgpt.com/c/aaa';
  const callbacks={};
  const intervalCallbacks=[];
  const requests=[];
  const hudMessages=[];
  const preferences=structuredClone(initialPreferences);
  let releaseRestore;
  let isRegistered=registered;
  let resolveInitialStatus=null;
  let initialStatusSeen=false;
  let appended=null;
  const els=new Map();
  const newElement=(tag='div')=>({
    tagName:tag.toUpperCase(),id:'',hidden:false,style:{setProperty(k,v){this[k]=v;},removeProperty(k){delete this[k];}},dataset:{},
    _text:'',title:'',className:'',children:[],listeners:{},attributes:{},
    set textContent(v){this._text=String(v);this.children=[];},
    get textContent(){return this._text+this.children.map(c=>c.textContent).join('');},
    setAttribute(name,value){this.attributes[name]=String(value);},
    addEventListener(name,cb){this.listeners[name]=cb;},
    append(...items){this.children.push(...items);},
    prepend(...items){this.children.unshift(...items);},
    replaceChildren(...items){this._text='';this.children=[...items];},
    focus(){this.focused=true;},
    querySelectorAll(){return [];},
    get scrollHeight(){
      return this.id==='chat-scroll'
        ? (els.get('chat-bubbles')?.children.length||0)*110+50
        : this.children.length*110;
    },
    getBoundingClientRect(){return {left:1000,top:96,width:300,height:390};},
    attachShadow() {
      const root={
        activeElement:null,
        getElementById(id){return els.get(id);},
        addEventListener(name,callback){callbacks['shadow:'+name]=callback;},
        set innerHTML(html) {
          for(const match of html.matchAll(/<[^>]*\bid="([^"]+)"[^>]*>/g)){
            const node=newElement();
            node.id=match[1];
            node.hidden=/\shidden(?:\s|>)/.test(match[0]);
            els.set(match[1],node);
          }
        }
      };
      return root;
    }
  });
  const response={
    ok:true,visible:true,name:'Chopper-Developer',agentId:'a',active:true,
    connected:true,server:'http://127.0.0.1:8787',chatUrl,ui:'busy',
    updatedAt:Date.now(),
    chatSession:{user:5,assistant:4,total:9,startedAt:Date.now(),late:false},
    status:{
      name:'Chopper-Developer',role:'Developer',
      pending:3,sent24h:7,sentCountIsLowerBound:false,
      lastOutbound:{peer:'Chopper-Reviewer',time:Date.now()/1000-45,status:'acknowledged'},
      lastInbound:{peer:'Chopper-Reviewer',time:Date.now()/1000-92,status:'pending'},
      task:'Building avatar editor',taskStatus:'working',
      lastMcp:Date.now()/1000-15,lastWake:Date.now()/1000-100,
      adapter:{state:'busy'},
      serverNow:175,
      jobs:[{name:"Timing",status:"running",createdAt:100,timeoutKnown:true,timeoutSeconds:120,deadlineAt:220}, {name:"Finished job",status:"succeeded",createdAt:100,finishedAt:110}]
    }
  };
  const location={href:chatUrl,pathname:'/c/aaa'};
  const document={
    readyState,body:{appendChild(el){appended=el;}},
    createElement:(tag)=>newElement(tag),
    addEventListener(name,fn){callbacks[name]=fn;}
  };
  const window={addEventListener(name,fn){callbacks[name]=fn;}};
  const chrome={
    runtime:{
      onMessage:{addListener(listener){hudMessages.push(listener);}},
      getURL(name){return 'chrome-extension://extension-id/'+name;},
      async sendMessage(msg) {
        requests.push(msg);
        if(msg.type==='network:hud-restore'){
          const saved=preferences.visibility;
          const result=isRegistered&&saved===true&&location.href===chatUrl
            ? {ok:true,visible:true,agentId:'a',name:'Chopper-Developer',role:'Developer',chatUrl}
            : {ok:true,visible:false};
          if(delayRestore)return new Promise(resolve=>{releaseRestore=()=>resolve(result);});
          return result;
        }
        if(msg.type==='network:hud-visibility-set'){
          preferences.visibility=msg.visible;return {ok:true,saved:true};
        }
        if(msg.type==='network:hud-theme-get')return {ok:true,theme:preferences.workspaceTheme||'dark'};
        if(msg.type==='network:hud-theme-set'){preferences.workspaceTheme=msg.theme;return {ok:true,theme:msg.theme};}
        if(msg.type==='network:hud-preferences-get')
          return {ok:true,pref:preferences['agentNetworkHud:'+msg.agentId]||{}};
        if(msg.type==='network:hud-preferences-set') {
          preferences['agentNetworkHud:'+msg.agentId]=msg.pref;
          return {ok:true,saved:true};
        }
        if(msg.type==='network:hud-open-dashboard') return {ok:true};
        if(msg.type==='network:hud-conversations') return {
          ok:true,agent_id:'a',agent_name:'Chopper-Developer',
          items:[
            {peer_id:'b',peer_name:'Chopper-Reviewer',message_count:4,pending_for_agent:1},
            {peer_id:'c',peer_name:'Another agent',message_count:1,pending_for_agent:0},
          ]
        };
        if(msg.type==='network:hud-messages') {
          if(msg.peerId==='c') return {
            ok:true,agent_id:'a',peer_id:'c',items:[
              {message_id:'c1',sender_id:'c',sender_name:'Another agent',
                created_at:170,status:'pending',body:'Hello'}
            ],has_more:false,next_cursor:null
          };
          if(msg.peerId!=='b')return {ok:false,error:'Unrelated conversation'};
          return {
            ok:true,agent_id:'a',peer_id:'b',
            items:msg.before ? [
              {message_id:'m1',sender_id:'a',sender_name:'Chopper-Developer',
                created_at:100,status:'acknowledged',body:'Old outbound'},
              {message_id:'m2',sender_id:'b',sender_name:'Chopper-Reviewer',
                created_at:120,status:'pending',body:'Old inbound'},
            ] : [
              {message_id:'m3',sender_id:'b',sender_name:'Chopper-Reviewer',
                created_at:200,status:'pending',body:'<img onerror=alert(1)>'},
              {message_id:'m4',sender_id:'a',sender_name:'Chopper-Developer',
                created_at:230,status:'acknowledged',body:'Review received'}
            ],
            has_more:!msg.before,next_cursor:msg.before?null:'m3'
          };
        }
        assert.equal(msg.type,'network:hud-status');
        if (delayInitialStatus && !initialStatusSeen) {
          initialStatusSeen=true;
          return new Promise(resolve => {resolveInitialStatus=resolve;});
        }
        return isRegistered ? response : {ok:true,visible:false};
      }
    },
    storage:{local:{
      async get(key){return {[key]:preferences[key]};},
      async set(prefs){Object.assign(preferences,prefs);}
    }}
  };
  const context=vm.createContext({
    console,document,window,chrome,location,AgentNetworkStatus,AgentNetworkTheme,
    innerWidth:1440,innerHeight:800,
    setInterval(fn){intervalCallbacks.push(fn);return intervalCallbacks.length;},
  });
  vm.runInContext(script,context);
  const flush=async()=>{for(let i=0;i<5;i++)await new Promise(resolve=>setImmediate(resolve));};
  return {
    flush,els,preferences,requests,location,intervalCallbacks,
    setRegistered(value){isRegistered=value;},
    finishLoad(){document.readyState='complete';callbacks.load?.();},
    releaseRestore(){assert.ok(releaseRestore);releaseRestore();},

    resize(width,height){context.innerWidth=width;context.innerHeight=height;callbacks.resize?.();},
    dragTo(x,y){
      els.get('drag-handle').listeners.pointerdown({button:0,target:{closest:()=>null},pointerId:1,clientX:1000,clientY:96,preventDefault(){}});
      callbacks.pointermove({pointerId:1,clientX:x,clientY:y});
      callbacks.pointerup({pointerId:1});
    },
    setJobs(jobs){response.status.jobs=jobs;},
    setTodos(todos){response.status.todos=todos;},
    releaseInitialStatus(value={ok:true,visible:false}){
      assert.ok(resolveInitialStatus,'No pending status request');
      resolveInitialStatus(value);
    },
    async notify(message){
      let response;
      const answered = new Promise(resolve => {
        const handled = hudMessages.map(listener =>
          listener(message,null,payload => {response=payload;resolve();}));
        if(!handled.some(Boolean))resolve();
      });
      await answered;
      return response;
    },
    get host(){return appended;},
    click(id){els.get(id).listeners.click();},
    change(id,value){const e=els.get(id);if(typeof value==='boolean')e.checked=value;else e.value=value;e.listeners.change();},
    resizeWithPointer(dx,dy){
      els.get('resize-handle').listeners.pointerdown({button:0,pointerId:2,clientX:1300,clientY:486,preventDefault(){}});
      callbacks.pointermove({pointerId:2,clientX:1300+dx,clientY:486+dy});
      callbacks.pointerup({pointerId:2});
    },
    setUi(value){response.ui=value;},
    setNetworkDiagnostics(value){Object.assign(response,value);},
    setChatSession(value){response.chatSession=value;},
    setError(value){response.error=value;},
    async paletteKey(){callbacks['shadow:keydown']?.({key:'k',ctrlKey:true,preventDefault(){},stopPropagation(){}});await flush();},
    clickPeer(index){els.get('chat-peers').children[index].listeners.click();},
    scrollToTop(){els.get('chat-scroll').scrollTop=0;els.get('chat-scroll').listeners.scroll();},
    async pressKey(key){callbacks['shadow:keydown']?.({key,preventDefault(){},stopPropagation(){},shiftKey:false});await flush();}
  };
}

async function showHud(page) {
  const result=await page.notify({
    type:'network:hud-show',agentId:'a',name:'Chopper-Developer',
    role:'Developer',chatUrl:'https://chatgpt.com/c/aaa'
  });
  assert.equal(result.ok,true);
  await page.flush();
}

test('HUD stays absent until explicit Show and then renders its metadata',async()=>{
  const page=createPage();
  await page.flush();
  assert.equal(page.host,null);
  assert.deepEqual(page.requests.map(r=>r.type),['network:hud-restore'],'registered chat must not poll status automatically');
  await showHud(page);
  assert.ok(page.host);
  assert.equal(page.host.hidden,false);
  assert.equal(page.els.get('name').textContent,'Chopper-Developer');
  assert.equal(page.els.get('pending').textContent,'3');
  assert.equal(page.els.get('sent').textContent,'7');
  assert.equal(page.els.get('chat-user-count').textContent,'5');
  assert.equal(page.els.get('chat-assistant-count').textContent,'4');
  assert.equal(page.els.get('chat-total-count').textContent,'9');
  assert.equal(page.els.get('last-out').textContent,'Chopper-Reviewer');
  assert.match(page.els.get('last-out-time').textContent,/✓/);
  assert.equal(page.els.get('last-in').textContent,'Chopper-Reviewer');
  assert.equal(page.els.get('ui-state').textContent,'Генерация');
  assert.equal(page.els.get('push').textContent,'Генерация');
  assert.equal(page.els.get('task').textContent,'Building avatar editor');
  assert.deepEqual(Array.from(page.requests.filter(r=>!['network:hud-theme-get','network:hud-restore','network:hud-visibility-set'].includes(r.type)).map(r=>r.type)),[
    'network:hud-preferences-get','network:hud-preferences-set','network:hud-status'
  ]);
  assert.equal(JSON.stringify(page.requests).includes('token'),false);
});

test('HUD can collapse, completely hide, stop polling, and reopen explicitly',async()=>{
  const page=createPage();
  await showHud(page);
  page.click('collapse');await page.flush();
  assert.equal(page.host.dataset.mode,'collapsed');
  page.click('hide');await page.flush();
  assert.equal(page.host.hidden,true);
  assert.equal(page.preferences.visibility,false);
  assert.equal(page.els.has('restore'),false);
  const before=page.requests.length;
  for(const callback of page.intervalCallbacks)callback();
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  assert.equal(page.requests.length,before);
  await showHud(page);
  assert.equal(page.host.dataset.mode,'full');
  assert.equal(page.host.hidden,false);
  assert.equal(page.preferences.visibility,true);
  page.click('dashboard');await page.flush();
  assert.equal(page.requests.at(-1).type,'network:hud-open-dashboard');
});

test('unregistered conversations never receive a floating widget',async()=>{
  const page=createPage(false);
  await page.flush();
  assert.equal(page.host,null);
});

test('HUD disappears on single-page chat navigation',async()=>{
  const page=createPage();
  await page.flush();
  await showHud(page);
  page.location.href='https://chatgpt.com/c/another-conversation';
  page.location.pathname='/c/another-conversation';
  for(const callback of page.intervalCallbacks)callback();
  await page.flush();
  assert.equal(page.host.hidden,true);
});

test('HUD chat button opens private read-only modal with peer list and message bubbles',async()=>{
  const page=createPage();await page.flush();await showHud(page);
  page.click('messages');await page.flush();
  assert.equal(page.els.get('chat-modal').hidden,false);
  assert.equal(page.els.get('chat-title').textContent,'Chopper-Developer');
  assert.equal(page.els.get('chat-peer-count').textContent,'2');
  assert.equal(page.els.get('chat-peer-title').textContent,'Chopper-Reviewer');
  const bubbles=page.els.get('chat-bubbles').children;
  assert.equal(bubbles.length,2);
  assert.ok(bubbles[0].className.includes('incoming'));
  assert.ok(bubbles[1].className.includes('outgoing'));
  assert.equal(bubbles[0].children[1].textContent,'<img onerror=alert(1)>');
  assert.equal(page.els.get('chat-older').hidden,false);
  assert.deepEqual(Array.from(page.requests.filter(r=>!['network:hud-theme-get','network:hud-restore','network:hud-visibility-set'].includes(r.type)).map(r=>r.type)),[
    'network:hud-preferences-get','network:hud-preferences-set','network:hud-status',
    'network:hud-conversations','network:hud-messages'
  ]);
  assert.equal(JSON.stringify(page.requests).includes('token'),false);
  assert.equal(JSON.stringify(page.requests).includes('body'),false);
});

test('HUD chat scroll loads older messages without jumping and can switch peer',async()=>{
  const page=createPage();await page.flush();await showHud(page);page.click('messages');await page.flush();
  page.scrollToTop();await page.flush();
  const bubbles=page.els.get('chat-bubbles').children;
  assert.equal(bubbles.length,4);
  assert.equal(bubbles[0].children[1].textContent,'Old outbound');
  assert.equal(page.els.get('chat-older').hidden,true);
  assert.ok(page.els.get('chat-scroll').scrollTop>0);
  page.clickPeer(1);await page.flush();
  assert.equal(page.els.get('chat-peer-title').textContent,'Another agent');
  assert.equal(page.els.get('chat-bubbles').children.length,1);
  assert.equal(page.els.get('chat-bubbles').children[0].children[1].textContent,'Hello');
});

test('HUD modal closes on Escape and is dismissed on chat navigation',async()=>{
  const page=createPage();await page.flush();await showHud(page);page.click('messages');await page.flush();
  await page.pressKey('Escape');
  assert.equal(page.els.get('chat-modal').hidden,true);
  assert.equal(page.els.get('chat-bubbles').children.length,0);
  page.click('messages');await page.flush();
  page.location.href='https://chatgpt.com/c/another-conversation';
  page.location.pathname='/c/another-conversation';
  for(const callback of page.intervalCallbacks)callback();
  await page.flush();
  assert.equal(page.els.get('chat-modal').hidden,true);
  assert.equal(page.host.hidden,true);
});

test('Explicit Show displays HUD without waiting for the 12-second polling timer',async()=>{
  const page=createPage(false);
  await page.flush();
  assert.equal(page.host,null);
  page.setRegistered(true);
  const result=await page.notify({
    type:'network:hud-show',agentId:'a',name:'Chopper-Developer',
    role:'Developer',chatUrl:'https://chatgpt.com/c/aaa'
  });
  assert.equal(result.ok,true);
  assert.ok(page.host);
  assert.equal(page.host.hidden,false);
  assert.equal(page.host.dataset.mode,'full');
  assert.equal(page.els.get('name').textContent,'Chopper-Developer');
  await page.flush();
  assert.equal(page.els.get('pending').textContent,'3');
});

test('Explicit Show reopens a completely hidden HUD',async()=>{
  const page=createPage();await page.flush();await showHud(page);
  page.click('hide');await page.flush();
  assert.equal(page.host.hidden,true);
  const response=await page.notify({
    type:'network:hud-show',agentId:'a',name:'Chopper-Developer',
    role:'Developer',chatUrl:'https://chatgpt.com/c/aaa'
  });
  await page.flush();
  assert.equal(response.ok,true);
  assert.equal(page.host.dataset.mode,'full');
  assert.equal(page.host.hidden,false);
});

test('Start notification for a different conversation cannot show a HUD',async()=>{
  const page=createPage(false);await page.flush();
  const result=await page.notify({
    type:'network:hud-show',agentId:'a',name:'Unrelated agent',
    chatUrl:'https://chatgpt.com/c/another'
  });
  assert.equal(result.ok,false);
  assert.equal(page.host,null);
});

test('Explicit Show cannot be hidden by a stale status poll',async()=>{
  const page=createPage(true,{delayInitialStatus:true});
  await page.flush();
  assert.equal(page.host,null);
  const first=await page.notify({
    type:'network:hud-show',agentId:'a',name:'Chopper-Developer',
    role:'Developer',chatUrl:'https://chatgpt.com/c/aaa'
  });
  assert.equal(first.ok,true);
  assert.equal(page.host.hidden,false);
  assert.equal(page.els.get('ui-state').textContent,'Подключаюсь…');
  // A second manual Show supersedes the earlier in-flight request.
  const second=await page.notify({
    type:'network:hud-show',agentId:'a',name:'Chopper-Developer',
    role:'Developer',chatUrl:'https://chatgpt.com/c/aaa'
  });
  assert.equal(second.ok,true);
  page.releaseInitialStatus();
  await page.flush();
  assert.equal(page.host.hidden,false);
  assert.equal(page.els.get('pending').textContent,'3');
});

test('HUD shows active job cards and hides section when all jobs finish',async()=>{
  const page=createPage();
  await page.notify({type:'network:hud-show',agentId:'a',name:'Chopper-Developer',chatUrl:page.location.href});
  await page.flush();
  const text=page.els.get('jobs').textContent;
  assert.match(text,/Timing/);
  assert.match(text,/1 мин 15 сек/);
  assert.match(text,/Таймаут2 мин 0 сек/);
  assert.ok(text.includes(new Date(220000).toLocaleString('ru-RU')));
  assert.doesNotMatch(text,/Finished job/);
  assert.equal(page.els.get('jobs').children.length,1);
  assert.equal(page.els.get('jobs').children[0].className,'job-card');
  assert.equal(page.els.get('jobs-row').hidden,false);
  page.setJobs([{name:'Done',status:'succeeded'}]);
  for(const callback of page.intervalCallbacks)callback();
  await page.flush();
  assert.equal(page.els.get('jobs-row').hidden,true);
  assert.equal(page.els.get('jobs').children.length,0);
});

test('HUD renders numbered colored step dots and failure names after chain completion',async()=>{
  const page=createPage();
  await showHud(page);
  const steps=[
    {position:1,name:'Build',status:'succeeded',exitCode:0,failFast:true},
    {position:2,name:'Lint <unsafe>',status:'failed',exitCode:2,failFast:false},
    {position:3,name:'Tests',status:'running'},
    {position:4,name:'Final',status:'queued'},
  ];
  page.setJobs([{name:'Validation',status:'running',createdAt:100,steps}]);
  await page.intervalCallbacks[0]();await page.flush();
  const card=page.els.get('jobs').children[0];
  const dots=card.children.find(e=>e.className==='job-step-dots');
  assert.deepEqual(dots.children.map(e=>e.className),
    ['job-step-dot succeeded','job-step-dot failed','job-step-dot running','job-step-dot queued']);
  assert.match(card.textContent,/2\/4 завершено/);
  assert.match(card.textContent,/1 в очереди/);
  assert.match(card.textContent,/Lint <unsafe> — Ошибка/);
  assert.match(dots.children[1].title,/exit 2/);
  page.setJobs([{name:'Validation',status:'failed',finishedAt:175,createdAt:100,
    steps:[...steps.slice(0,2),{position:3,name:'Tests',status:'succeeded'},
      {position:4,name:'Final',status:'skipped'}]}]);
  await page.intervalCallbacks[0]();await page.flush();
  assert.equal(page.els.get('jobs-row').hidden,false);
  assert.match(page.els.get('jobs').textContent,/3\/4 завершено/);
  assert.match(page.els.get('jobs').textContent,/1 пропущено/);
});

test('HUD renders current TODO status and literal expandable descriptions',async()=>{
  const page=createPage();
  const items=[{id:'one',title:'Code',done:true},{id:'two',title:'Tests',description:'<img onerror=alert(1)>',done:false}];
  page.setTodos(items);
  await showHud(page);
  const list=page.els.get('todos');
  assert.equal(page.els.get('todo-row').hidden,false);
  assert.match(list.textContent,/1 \/ 2 выполнено/);
  assert.equal(list.children[1].className,'todo-item done');
  assert.match(list.children[2].textContent,/<img onerror=alert\(1\)>/);
  const detail=list.children[2].children[1];
  assert.equal(detail.tagName,'DETAILS');
  for(const callback of page.intervalCallbacks)callback();
  await page.flush();
  assert.equal(list.children[2].children[1],detail);
  page.setTodos(items.map(t=>({...t,done:true})));
  for(const callback of page.intervalCallbacks)callback();
  await page.flush();
  assert.match(list.textContent,/2 \/ 2 выполнено/);
});

test('HUD clamps saved drag coordinates to leave room for scrollable content',async()=>{
  const page=createPage();
  page.preferences['agentNetworkHud:a']={mode:'full',x:1390,y:790};
  await showHud(page);
  assert.equal(page.host.style.left,'1136px');
  assert.equal(page.host.style['--hud-top'],'516px');
  page.resize(400,420);
  assert.equal(page.host.style.left,'126px');
  assert.equal(page.host.style['--hud-top'],'136px');
  page.click('collapse');
  page.dragTo(400,420);
  assert.equal(page.host.style['--hud-top'],'362px');
  page.click('collapse');
  assert.equal(page.host.style['--hud-top'],'136px');
  assert.equal(page.host.style.left,'126px');
  page.resize(240,200);
  assert.equal(page.host.style.left,'12px');
  assert.equal(page.host.style['--hud-top'],'4px');
});
test('HUD keeps the current body scroll offset during metadata refresh',async()=>{
  const page=createPage();await showHud(page);
  page.els.get('hud-body').scrollTop=175;
  page.setTodos([{todo_id:'todo-1',title:'Next task',done:false}]);
  page.intervalCallbacks[0]();await page.flush();
  assert.equal(page.els.get('hud-body').scrollTop,175);
});


test('V2 HUD tabs preserve scroll position and save selected tab',async()=>{
  const page=createPage();await showHud(page);
  page.els.get('hud-body').scrollTop=85;
  page.click('tab-jobs');await page.flush();
  assert.equal(page.els.get('panel-jobs').hidden,false);
  assert.equal(page.els.get('panel-overview').hidden,true);
  assert.equal(page.els.get('tab-jobs').attributes['aria-selected'],'true');
  assert.equal(page.preferences['agentNetworkHud:a'].tab,'jobs');
  page.els.get('hud-body').scrollTop=40;
  page.click('tab-overview');await page.flush();
  assert.equal(page.els.get('hud-body').scrollTop,85);
  page.click('tab-jobs');await page.flush();
  assert.equal(page.els.get('hud-body').scrollTop,40);
});

test('V2 HUD supports dock, resize, widget preferences, reset and scoped palette',async()=>{
  const page=createPage();await showHud(page);
  page.click('hud-settings');
  assert.equal(page.els.get('layout-settings').hidden,false);
  page.click('dock-left');await page.flush();
  assert.equal(page.host.dataset.dock,'left');
  assert.equal(page.host.style.left,'8px');
  page.change('hud-width','400');await page.flush();
  assert.equal(page.host.style['--hud-width'],'400px');
  page.change('widget-counts-toggle',false);await page.flush();
  assert.equal(page.els.get('widget-counts').hidden,true);
  page.change('hud-theme','light');await page.flush();
  assert.equal(page.host.dataset.theme,'light');
  assert.equal(page.preferences.workspaceTheme,'light');
  page.resizeWithPointer(80,60);await page.flush();
  assert.equal(page.preferences['agentNetworkHud:a'].height,450);
  assert.equal(page.preferences['agentNetworkHud:a'].width,380);
  assert.equal(page.preferences['agentNetworkHud:a'].widgets.counts,false);
  await page.paletteKey();
  assert.equal(page.els.get('hud-command').hidden,false);
  assert.ok(page.els.get('hud-command-results').children.some(b=>b.textContent==='Jobs'));
  page.els.get('hud-command-results').children.find(b=>b.textContent==='Jobs').listeners.click();
  assert.equal(page.els.get('panel-jobs').hidden,false);
  page.click('hud-reset');await page.flush();
  assert.equal(page.host.dataset.dock,'free');
  assert.equal(page.preferences['agentNetworkHud:a'].width,null);
  assert.equal(page.preferences['agentNetworkHud:a'].widgets.counts,false);
});

test('UI invalidation refreshes visible HUD immediately, but cannot reveal hidden HUD',async()=>{
  const page=createPage();
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  assert.ok(!page.host);
  await showHud(page);
  const count=page.requests.filter(r=>r.type==='network:hud-status').length;
  page.setUi('idle');
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  assert.equal(page.requests.filter(r=>r.type==='network:hud-status').length,count+1);
  assert.notEqual(page.els.get('ui-state').textContent,'Генерация');
  page.location.href='https://chatgpt.com/c/other';
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  assert.equal(page.host.hidden,true);
});


test('HUD uses global theme, ignores legacy agent theme, and updates without reopening',async()=>{
  const page=createPage();
  page.preferences.workspaceTheme='light';
  page.preferences['agentNetworkHud:a']={mode:'full',x:null,y:null,theme:'dark'};
  await showHud(page);
  await page.flush();
  assert.equal(page.host.dataset.theme,'light');
  page.click('collapse');await page.flush();
  page.preferences.workspaceTheme='dark';
  await page.notify({type:'network:theme-changed'});await page.flush();
  assert.equal(page.host.dataset.theme,'dark');
  assert.equal(page.els.get('hud-theme').value,'dark');
  assert.equal(page.host.dataset.mode,'collapsed');
  assert.equal(Object.hasOwn(page.preferences['agentNetworkHud:a'],'theme'),false);
});
test('theme invalidation cannot create a hidden HUD',async()=>{
  const page=createPage();
  await page.notify({type:'network:theme-changed'});await page.flush();
  assert.ok(!page.host);
  assert.deepEqual(page.requests.map(r=>r.type),['network:hud-restore']);
});


test('open HUD and selected tab restore after full load, preserving collapsed mode',async()=>{
  const page=createPage();
  await showHud(page);
  page.click('tab-jobs');page.click('collapse');await page.flush();
  const reloaded=createPage(true,{initialPreferences:page.preferences,readyState:'interactive'});
  await reloaded.flush();
  assert.equal(reloaded.host,null);
  assert.equal(reloaded.requests.length,0);
  reloaded.finishLoad();await reloaded.flush();
  assert.equal(reloaded.host.hidden,false);
  assert.equal(reloaded.host.dataset.mode,'collapsed');
  assert.equal(reloaded.els.get('panel-jobs').hidden,false);
  assert.equal(reloaded.requests.filter(r=>r.type==='network:hud-visibility-set').length,0);
  reloaded.click('hide');await reloaded.flush();
  const closed=createPage(true,{initialPreferences:reloaded.preferences});
  await closed.flush();
  assert.equal(closed.host,null);
  assert.deepEqual(closed.requests.map(r=>r.type),['network:hud-restore']);
});
test('late poll cannot reopen a closed HUD or restore its private data',async()=>{
  const page=createPage(true,{delayInitialStatus:true});
  await showHud(page);
  page.click('hide');await page.flush();
  page.releaseInitialStatus({ok:true,visible:true,agentId:'a',chatUrl:page.location.href});
  await page.flush();
  assert.equal(page.host.hidden,true);
  assert.equal(page.preferences.visibility,false);
});
test('late initial restore cannot undo a newer manual close',async()=>{
  const page=createPage(true,{delayRestore:true,initialPreferences:{visibility:true}});
  await page.flush();
  await showHud(page);page.click('hide');await page.flush();
  page.releaseRestore();await page.flush();
  assert.equal(page.host.hidden,true);
  assert.equal(page.preferences.visibility,false);
});
test('SPA navigation hides old HUD, restores only the opted-in conversation',async()=>{
  const page=createPage();await showHud(page);
  page.location.href='https://chatgpt.com/c/other';
  page.location.pathname='/c/other';
  for(const cb of page.intervalCallbacks)cb();
  await page.flush();assert.equal(page.host.hidden,true);
  page.location.href='https://chatgpt.com/c/aaa';
  page.location.pathname='/c/aaa';
  for(const cb of page.intervalCallbacks)cb();
  await page.flush();assert.equal(page.host.hidden,false);
});
test('Jobs badge counts running parent jobs and executing steps; overview shows only current work',async()=>{
  const page=createPage();await showHud(page);
  page.setJobs([
    {name:'Old running',status:'running',createdAt:90},
    {name:'Current chain',status:'running',createdAt:100,steps:[
      {position:1,name:'Build',status:'succeeded'},
      {position:2,name:'Tests',status:'running'},
      {position:3,name:'Review',status:'queued'},
    ]},
    {name:'Finished chain',status:'succeeded',steps:[{position:1,status:'succeeded'}]},
  ]);
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  const badge=page.els.get('jobs-tab-count');
  assert.equal(badge.textContent,'3');assert.equal(badge.hidden,false);
  assert.match(page.els.get('tab-jobs').title,/ожидает шагов: 1/);
  const card=page.els.get('current-job');
  assert.equal(page.els.get('current-job-section').hidden,false);
  assert.match(card.textContent,/Current chain/);
  assert.match(card.textContent,/1\/3 шагов/);
  assert.match(card.textContent,/1 мин 15 сек/);
  assert.doesNotMatch(card.textContent,/Finished chain|Old running/);
  assert.equal(page.els.get('current-job-open').textContent,'Все Jobs (2)');
  page.click('current-job-open');await page.flush();
  assert.equal(page.els.get('panel-jobs').hidden,false);
  page.setJobs([{name:'Finished chain',status:'succeeded',steps:[{position:1,status:'succeeded'}]}]);
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  assert.equal(badge.hidden,true);
  assert.equal(page.els.get('current-job-section').hidden,true);
  assert.equal(card.children.length,0);
  assert.match(page.els.get('jobs').textContent,/Finished chain/);
});


test('visible HUD recovers missing baseline and renders updated message counts without reopening',async()=>{
  const page=createPage();page.setChatSession(null);
  await showHud(page);
  assert.equal(page.els.get('chat-total-count').textContent,'—');
  assert.match(page.els.get('chat-count-note').textContent,/Ожидание/);
  const host=page.host;
  page.setChatSession({user:0,assistant:0,total:0,startedAt:100,late:true});
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  assert.equal(page.els.get('chat-total-count').textContent,'0');
  page.setChatSession({user:1,assistant:2,total:3,startedAt:100,late:true});
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  assert.equal(page.els.get('chat-user-count').textContent,'1');
  assert.equal(page.els.get('chat-assistant-count').textContent,'2');
  assert.equal(page.els.get('chat-total-count').textContent,'3');
  assert.equal(page.host,host);
});


test('HUD exposes stale network PUSH blocker and clears it after recovery',async()=>{
  const page=createPage();
  page.setNetworkDiagnostics({ui:'unknown',network:'unknown',activeRequests:1,uiReason:'stale network completion request'});
  await showHud(page);
  assert.match(page.els.get('state-reason').textContent,/устаревший сетевой запрос/);
  assert.match(page.els.get('push').title,/stale network completion request/);
  assert.match(page.els.get('push').title,/Requests: 1/);
  page.setNetworkDiagnostics({ui:'idle',network:'idle',activeRequests:0,uiReason:'composer ready, no generation'});
  await page.notify({type:'network:ui-invalidate'});await page.flush();
  assert.doesNotMatch(page.els.get('state-reason').textContent,/устаревший сетевой запрос/);
});
