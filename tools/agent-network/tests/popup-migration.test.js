const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');

const AgentNetworkStatus=require('../extension/agent-status.js');
const code=fs.readFileSync(path.join(__dirname,'../extension/popup.js'),'utf8');
const html=fs.readFileSync(path.join(__dirname,'../extension/popup.html'),'utf8');
const SOURCE='https://chatgpt.com/c/old-chat';
const DEST='https://chatgpt.com/';
const EXISTING={
  name:'Existing-Worker',role:'Developer',purpose:'Build apps',description:'3D + Python',
  agentId:'agent-uuid',chatUrl:SOURCE,active:true,
};
function createPopup({migrateFails=false,registered=false,agents=[EXISTING],
  deletedBound=false,bindConflictOnce=false,legacyPrimary=false,
  takeover=false,allowTakeover=true,deferred=null,deferredCancelBlocked=false,clipboardFails=false,pendingTransfer=null,jobs=[],todos=null}={}) {
  const elements=new Map();
  const el=id=>{
    if(!elements.has(id)){
      const element={
        id,value:'',_text:'',disabled:false,hidden:id==='migration-confirm',
        set textContent(v){this._text=String(v);this.children=[];},
        get textContent(){return this._text+this.children.map(c=>c.textContent).join('');},
        listeners:{},children:[],label:'',
        addEventListener(name,callback){this.listeners[name]=callback;},
        replaceChildren(...nodes){this._text='';this.children=nodes;},
        append(...nodes){this.children.push(...nodes);},
      };
      elements.set(id,element);
    }
    return elements.get(id);
  };
  let onDOMContentLoaded;
  const messages=[];
  const copied=[];
  let current=registered?{
    name:'Existing-Worker',role:'Developer',purpose:'Build apps',description:'3D + Python',
    active:true,agentId:'agent-uuid',chatUrl:SOURCE,bootstrapDone:true,
  }:null;
  let adminConfigured=false;
  let pendingDeferred=deferred;
  let schedule=null;
  let currentTeams=[{team_id:'default',name:'default'}];
  const secret='TEST_ADMIN_SECRET_'.repeat(4);
  const chrome={
    tabs:{async query(){return [{id:5,url:DEST}];}},
    runtime:{async sendMessage(msg){
      messages.push(msg);
      switch(msg.type){
        case 'network:status':return {
          ok:true,server:'http://127.0.0.1:8787',
          entry:current,deferredBinding:pendingDeferred,pendingTransfer,
          connected:!!current,ui:{state:'idle',network:'idle'},
        };
        case 'network:available-agents':
          if(deletedBound && current) {current=null;return {ok:true,items:[],removedCurrent:true};}
          return {ok:true,items:current?[]:agents};
        case 'network:jobs':return {ok:true,jobs,todos,serverNow:175};
        case 'network:schedule-get':
          return {ok:true,schedule};
        case 'network:schedule-set':
          schedule={...msg.schedule};
          return {ok:true,schedule};
        case 'network:schedule-run':
          return {ok:true,sent:true,reason:'Пробуждение отправлено'};
        case 'network:admin-status':
          return {ok:true,configured:adminConfigured,
                  teams:[{name:'default'},{name:'Dev'},{name:'QA'}],
                  agentTeams:current?currentTeams:[]};
        case 'network:admin-connect':
          if(msg.adminToken!==secret) return {ok:false,error:'Invalid admin token'};
          adminConfigured=true;
          return {ok:true,configured:true,teams:[{name:'default'}]};
        case 'network:admin-clear':
          adminConfigured=false;
          return {ok:true,configured:false};
        case 'network:admin-set-teams':
          if(!adminConfigured || !current) return {ok:false,error:'Denied'};
          currentTeams=msg.teams.map(name=>({team_id:name,name}));
          return {ok:true,agent:{agent_id:current.agentId,teams:currentTeams}};
        case 'network:runtime-migration-preview': {
          const agent=agents.find(a=>a.agentId===msg.agentId);
          if(!agent?.runtime || agent.runtime.connected || agent.runtime.codex_lease_id)
            return {ok:false,error:'Stop Codex first'};
          return {ok:true,agentId:agent.agentId,name:agent.name,runtime:agent.runtime,
            toChatUrl:DEST,server:'http://127.0.0.1:8787'};
        }
        case 'network:migration-preview': {
          const agent=agents.find(a=>a.agentId===msg.agentId);
          if(!agent) return {ok:false,error:'Agent not found'};
          return {ok:true,migrate:true,agentId:agent.agentId,name:agent.name,
            fromChatUrl:agent.chatUrl,toChatUrl:DEST,needsNewChat:true,
            rotatesPrimary:legacyPrimary,takeover,
            serverSourceTokenId:takeover?'remote-C-credential':null,
            serverSourceChatUrl:takeover?
              'https://chatgpt.com/c/live-foreign-C':null};
        }
        case 'network:migrate':
          if(migrateFails)return {ok:false,error:'Failed validation'};
          current={...EXISTING,active:true,bootstrapDone:true};
          return {ok:true,migrated:true,name:'Existing-Worker',agentId:'agent-uuid'};
        case 'network:confirm-deferred':
          if(msg.expectedDestination!==pendingDeferred?.targetUrl)
            return {ok:false,error:'Destination changed'};
          pendingDeferred=null;
          current={...EXISTING,bootstrapDone:true,active:true};
          return {ok:true,linked:true};
        case 'network:cancel-deferred':
          if(deferredCancelBlocked)
            return {ok:true,cancelled:false,reason:'in_progress'};
          pendingDeferred=null;
          return {ok:true,cancelled:true};
        case 'network:unlink':
          current=null;
          return {ok:true,unlinked:true};
        case 'network:copy-bootstrap':
          return {ok:true,text:'agent_id: agent-uuid\ntoken: PRIVATE_TEST_TOKEN'};
        case 'network:repeat-bootstrap':
          return {ok:true,sent:true,agentId:current?.agentId};
        case 'network:update-token':
          return {ok:true,updated:true,agentId:current?.agentId};
        case 'network:start':
          if(bindConflictOnce && !msg.profile.rebind)
            return {ok:false,error:'Agent or chat already has an active binding'};
          current={...msg.profile,active:true,bootstrapDone:true};
          return {ok:true,created:true};
        default:return {ok:false,error:'Unexpected '+msg.type};
      }
    }},
    permissions:{async contains(){return true;},async request(){return true;}},
  };
  const document={
    getElementById:el,
    createElement:()=>({
      value:'',label:'',_text:'',disabled:false,listeners:{},children:[],
      set textContent(v){this._text=String(v);this.children=[];},
      get textContent(){return this._text+this.children.map(c=>c.textContent).join('');},
      append(...nodes){this.children.push(...nodes);},
      addEventListener(name,callback){this.listeners[name]=callback;},
    }),
    addEventListener(name,callback){
      if(name==='DOMContentLoaded')onDOMContentLoaded=callback;
    },
  };
  vm.runInNewContext(code,{document,chrome,URL,console,AgentNetworkStatus,setInterval(){},
    navigator:{clipboard:{async writeText(value){if(clipboardFails)throw Error('Clipboard denied');copied.push(value);}}},
    confirm(){return allowTakeover;},
  });
  const click=async id=>{
    const callback=el(id).listeners.click;
    assert.equal(typeof callback,'function','no click listener on '+id);
    await callback();
  };
  const setName=value=>{
    el('name').value=value;
    el('name').listeners.input();
  };
  return {
    el,click,setName,messages,copied,
    async ready(){assert.ok(onDOMContentLoaded);await onDOMContentLoaded();}
  };
}

test('retryable orphan recovery popup shows automatic verification and safe local reset',async()=>{
  const ui=createPopup({deferred:{kind:'migrate',state:'recovery_retry',
    error:'Lookup temporarily unavailable',phase:'server_request'}});
  await ui.ready();
  assert.equal(ui.el('confirm-deferred').hidden,true);
  assert.equal(ui.el('cancel-deferred').hidden,false);
  assert.match(ui.el('cancel-deferred').textContent,/Сбросить ожидание/);
  assert.match(ui.el('status').textContent,/автоматически повторит проверку/);
  assert.match(ui.el('status').textContent,/НЕ повторяется/);
});

test('orphan recovery popup shows honest repair/reset status',async()=>{
  const ui=createPopup({deferred:{kind:'start',state:'recovery_required',
    error:'Токен привязки на сервере уже выдан, локальный токен потерян'}});
  await ui.ready();
  assert.equal(ui.el('confirm-deferred').hidden,true);
  assert.equal(ui.el('cancel-deferred').hidden,false);
  assert.match(ui.el('cancel-deferred').textContent,/Сбросить ожидание/);
  assert.match(ui.el('status').textContent,/локальный токен потерян/);
  assert.match(ui.el('status').textContent,/НЕ отзовёт/);
});

test('deferred destination requires an explicit URL confirmation in the popup',async()=>{
  const target='https://chatgpt.com/c/44444444-4444-4444-4444-444444444444';
  const ui=createPopup({deferred:{kind:'migrate',state:'confirm_destination',
    targetUrl:target}});
  await ui.ready();
  assert.equal(ui.el('confirm-deferred').hidden,false);
  assert.equal(ui.el('cancel-deferred').hidden,false);
  assert.match(ui.el('status').textContent,/44444444-4444/);
  assert.equal(ui.messages.some(m=>m.type==='network:confirm-deferred'),false);
  await ui.click('confirm-deferred');
  const call=ui.messages.find(m=>m.type==='network:confirm-deferred');
  assert.equal(call.expectedDestination,target);
  assert.match(ui.el('status').textContent,/привязан/);
  assert.equal(ui.el('confirm-deferred').hidden,true);
});

test('popup never claims successful cancellation while binding is processing',async()=>{
  const ui=createPopup({deferred:{kind:'start',state:'processing'},
    deferredCancelBlocked:true});
  await ui.ready();
  assert.equal(ui.el('confirm-deferred').hidden,true);
  assert.equal(ui.el('cancel-deferred').hidden,true);
  // A stale popup may still issue the click while operation starts.
  await ui.click('cancel-deferred');
  assert.match(ui.el('status').textContent,/Отмена невозможна/);
  assert.ok(ui.messages.some(m=>m.type==='network:cancel-deferred'));
});

test('selecting existing local agent fills original profile, Start requires confirmation',async()=>{
  const ui=createPopup();
  await ui.ready();
  assert.equal(ui.el('known-agents').children[0].value,'Existing-Worker');
  assert.equal(ui.el('migration-confirm').hidden,true);
  ui.setName('Existing-Worker');
  assert.equal(ui.el('role').value,'Developer');
  assert.equal(ui.el('purpose').value,'Build apps');
  assert.equal(ui.el('description').value,'3D + Python');
  assert.equal(ui.el('role').disabled,true);
  await ui.click('start');
  assert.equal(ui.el('migration-confirm').hidden,false);
  assert.match(ui.el('migration-description').textContent,/Existing-Worker/);
  assert.match(ui.el('migration-description').textContent,/old-chat/);
  assert.equal(ui.messages.some(m=>m.type==='network:migrate'),false);
  assert.equal(ui.messages.some(m=>m.type==='network:start'),false);
});

test('legacy primary migration preview confirms automatic rotation, not manual Dashboard action',async()=>{
  const ui=createPopup({legacyPrimary:true});
  await ui.ready();
  ui.setName('Existing-Worker');
  await ui.click('start');
  assert.match(ui.el('migration-description').textContent,
               /автоматически отзовёт/);
  assert.match(ui.el('migration-description').textContent,
               /Другие клиенты со старым токеном потеряют доступ/);
  await ui.click('confirm-migration');
  assert.equal(ui.messages.filter(m=>m.type==='network:migrate').length,1);
  assert.equal(ui.el('migration-confirm').hidden,true);
});

test('foreign C takeover is clearly displayed and requires separate explicit consent',async()=>{
  const denied=createPopup({takeover:true,allowTakeover:false});
  await denied.ready();
  denied.setName('Existing-Worker');
  await denied.click('start');
  assert.match(denied.el('migration-description').textContent,
               /ДРУГОМУ чату/);
  assert.match(denied.el('migration-description').textContent,
               /live-foreign-C/);
  await denied.click('confirm-migration');
  assert.equal(denied.messages.some(m=>m.type==='network:migrate'),false,
    'Declining takeover must not migrate agent');

  const allowed=createPopup({takeover:true,allowTakeover:true});
  await allowed.ready();
  allowed.setName('Existing-Worker');
  await allowed.click('start');
  await allowed.click('confirm-migration');
  const call=allowed.messages.find(m=>m.type==='network:migrate');
  assert.equal(call.allowTakeover,true);
  assert.equal(call.expectedServerTokenId,'remote-C-credential');
  assert.equal(call.expectedServerChatUrl,
               'https://chatgpt.com/c/live-foreign-C');
});

test('Confirm transfers selected existing agent without creating a new one',async()=>{
  const ui=createPopup();await ui.ready();
  ui.setName('Existing-Worker');
  await ui.click('start');
  await ui.click('confirm-migration');
  const call=ui.messages.find(m=>m.type==='network:migrate');
  assert.equal(call.agentId,'agent-uuid');
  assert.equal(call.fromChatUrl,SOURCE);
  assert.equal(call.expectedDestination,DEST);
  assert.equal(ui.messages.some(m=>m.type==='network:start'),false);
  assert.equal(ui.el('migration-confirm').hidden,true);
  assert.equal(ui.el('name').disabled,true);
  assert.equal(ui.el('role').disabled,false);
  assert.match(ui.el('status').textContent,/перенесён/);
});

test('duplicate local names have distinct selection values and migrate by agent ID',async()=>{
  const stale={...EXISTING,agentId:'deleted-uuid',role:'Obsolete',
               chatUrl:'https://chatgpt.com/c/deleted'};
  const ui=createPopup({agents:[stale,EXISTING]});
  await ui.ready();
  const options=ui.el('known-agents').children.map(o=>o.value);
  assert.equal(new Set(options).size,2);
  assert.ok(options[1].includes('agent-uuid'));
  ui.setName(options[1]);
  assert.equal(ui.el('role').value,'Developer');
  await ui.click('start');
  const preview=ui.messages.find(m=>m.type==='network:migration-preview');
  assert.equal(preview.agentId,'agent-uuid');
  assert.equal(preview.name,'Existing-Worker');
  assert.equal(ui.el('migration-confirm').hidden,false);
});

test('long duplicate agent name fits the input, but long NEW agent name is rejected',async()=>{
  const name='R'.repeat(64);
  const one={...EXISTING,name,agentId:'12345678-1234-1234-1234-123456789abc'};
  const two={...EXISTING,name,agentId:'87654321-4321-4321-4321-cba987654321'};
  const ui=createPopup({agents:[one,two]});
  await ui.ready();
  const values=ui.el('known-agents').children.map(option=>option.value);
  const maxlength=Number(html.match(/id="name" maxlength="(\d+)"/)[1]);
  assert.equal(values[0].length,103);
  assert.ok(values.every(value=>value.length<=maxlength));
  ui.setName(values[1]);
  await ui.click('start');
  const call=ui.messages.find(m=>m.type==='network:migration-preview');
  assert.equal(call.agentId,two.agentId);
  assert.equal(ui.el('migration-confirm').hidden,false);
  ui.setName('Y'.repeat(65));
  ui.el('role').value='Worker';
  await ui.click('start');
  assert.match(ui.el('status').textContent,/64 символа/);
  assert.equal(ui.messages.some(m=>m.type==='network:start'),false);
});

test('surrogate-pair Unicode agent names remain selectable within input maxlength',async()=>{
  const name='𐐀'.repeat(64); // Deseret letter: 64 Python code points, 128 JS code units.
  const first={...EXISTING,name,agentId:'12345678-1234-1234-1234-123456789abc'};
  const second={...EXISTING,name,agentId:'87654321-4321-4321-4321-cba987654321'};
  const ui=createPopup({agents:[first,second]});
  await ui.ready();
  const options=ui.el('known-agents').children.map(o=>o.value);
  const maxlength=Number(html.match(/id="name" maxlength="(\d+)"/)[1]);
  assert.equal(options[0].length,167);
  assert.ok(options.every(value=>value.length<=maxlength));
  ui.setName(options[1]);
  await ui.click('start');
  assert.equal(ui.messages.find(m=>m.type==='network:migration-preview').agentId,second.agentId);
});

test('Cancel leaves existing agent untouched and hides confirmation',async()=>{
  const ui=createPopup();await ui.ready();
  ui.setName('Existing-Worker');
  await ui.click('start');
  await ui.click('cancel-migration');
  assert.equal(ui.el('migration-confirm').hidden,true);
  assert.equal(ui.messages.some(m=>m.type==='network:migrate'),false);
  assert.match(ui.el('status').textContent,/отменён/);
});

test('Failed migration leaves confirmation visible for retry',async()=>{
  const ui=createPopup({migrateFails:true});await ui.ready();
  ui.setName('Existing-Worker');
  await ui.click('start');
  await ui.click('confirm-migration');
  assert.equal(ui.el('migration-confirm').hidden,false);
  assert.match(ui.el('status').textContent,/Failed validation/);
  assert.equal(ui.el('start').disabled,false);
  assert.equal(ui.el('confirm-migration').disabled,false);
});

test('unknown name still uses normal new agent registration',async()=>{
  const ui=createPopup();await ui.ready();
  ui.setName('Fresh-Agent');
  ui.el('role').value='Tester';
  assert.equal(ui.el('role').disabled,false);
  await ui.click('start');
  assert.equal(ui.messages.filter(m=>m.type==='network:start').length,1);
  assert.equal(ui.messages.filter(m=>m.type==='network:migrate').length,0);
});


test('popup administrator can join multiple teams and remove memberships',async()=>{
  const ui=createPopup({registered:true});await ui.ready();
  assert.equal(ui.el('team-name').disabled,true);
  ui.el('admin-token').value='TEST_ADMIN_SECRET_'.repeat(4);
  await ui.click('admin-connect');
  assert.equal(ui.el('admin-token').value,'','secret must be cleared from the DOM');
  assert.equal(ui.el('team-name').disabled,false);
  assert.equal(ui.el('known-teams').children.length,3);
  assert.equal(ui.el('team-members').children.length,1);
  ui.el('team-name').value='Dev';
  await ui.click('team-add');
  ui.el('team-name').value='QA';
  await ui.click('team-add');
  assert.equal(ui.el('team-members').children.length,3);
  ui.el('team-members').children[0].listeners.click();
  assert.equal(ui.el('team-members').children.length,2);
  await ui.click('team-save');
  const saved=ui.messages.find(m=>m.type==='network:admin-set-teams');
  assert.deepEqual(Array.from(saved.teams),['Dev','QA']);
  assert.equal(ui.el('admin-info').textContent,'Команды агента сохранены.');
  await ui.click('admin-clear');
  assert.equal(ui.el('team-name').disabled,true);
  assert.equal(ui.el('team-save').disabled,true);
});

test('admin token is not part of agent profile or migration message',async()=>{
  const ui=createPopup();await ui.ready();
  ui.el('admin-token').value='TEST_ADMIN_SECRET_'.repeat(4);
  await ui.click('admin-connect');
  ui.el('name').value='New-Worker';
  ui.el('role').value='Worker';
  await ui.click('start');
  const registration=ui.messages.find(m=>m.type==='network:start');
  assert.ok(registration);
  assert.equal(JSON.stringify(registration).includes('TEST_ADMIN_SECRET_'),false);
  assert.equal('teams' in registration.profile,false);
  assert.equal(ui.messages.some(m=>m.type==='network:admin-set-teams'),false,
    'only explicit administrator Save can assign teams');
});

test('popup displays agent_id and offers safe reminder and rotated-token import',async()=>{
  const ui=createPopup({registered:true});
  await ui.ready();
  assert.equal(ui.el('agent-id-row').hidden,false);
  assert.equal(ui.el('agent-id').value,'agent-uuid');
  assert.equal(ui.el('repeat-bootstrap').disabled,false);
  await ui.click('copy-agent-id');
  assert.deepEqual(ui.copied,['agent-uuid']);
  await ui.click('repeat-bootstrap');
  assert.equal(ui.messages.filter(m=>m.type==='network:repeat-bootstrap').length,1);
  assert.match(ui.el('status').textContent,/повторно отправлено/);
  ui.el('agent-token-new').value='UPDATED_PRIVATE_TOKEN';
  await ui.click('agent-token-apply');
  assert.equal(ui.messages.some(m=>m.type==='network:update-token' &&
    m.token==='UPDATED_PRIVATE_TOKEN'),true);
  assert.equal(ui.el('agent-token-new').value,'');
  assert.match(ui.el('status').textContent,/обновлён/);
});

test('copy instructions writes the full bootstrap to clipboard without sending it',async()=>{
  const ui=createPopup({registered:true});
  await ui.ready();
  assert.equal(ui.el('copy-bootstrap').disabled,false);
  await ui.click('copy-bootstrap');
  assert.deepEqual(ui.copied,['agent_id: agent-uuid\ntoken: PRIVATE_TEST_TOKEN']);
  const request=ui.messages.find(m=>m.type==='network:copy-bootstrap');
  assert.equal(request.expectedAgentId,'agent-uuid');
  assert.equal(request.expectedChatUrl,SOURCE);
  assert.equal(ui.messages.some(m=>m.type==='network:repeat-bootstrap'),false);
  assert.match(ui.el('status').textContent,/скопированы/);
  assert.equal(ui.el('status').textContent.includes('PRIVATE_TEST_TOKEN'),false);
});

test('copy instructions is disabled while a transfer awaits confirmation',async()=>{
  const ui=createPopup({registered:true,pendingTransfer:{toChatUrl:DEST}});
  await ui.ready();
  assert.equal(ui.el('copy-bootstrap').disabled,true);
  await ui.click('copy-bootstrap');
  assert.equal(ui.messages.some(m=>m.type==='network:copy-bootstrap'),false);
  assert.deepEqual(ui.copied,[]);
});

test('clipboard failure reports failure without exposing the token',async()=>{
  const ui=createPopup({registered:true,clipboardFails:true});
  await ui.ready();
  await ui.click('copy-bootstrap');
  assert.deepEqual(ui.copied,[]);
  assert.match(ui.el('status').textContent,/Не удалось скопировать/);
  assert.equal(ui.el('copy-bootstrap').disabled,false);
  assert.equal(ui.el('status').textContent.includes('PRIVATE_TEST_TOKEN'),false);
});

test('popup resets binding after authoritative cleanup deletes current agent',async()=>{
  const ui=createPopup({registered:true,deletedBound:true});
  await ui.ready();
  assert.equal(ui.el('name').disabled,false);
  assert.equal(ui.el('agent-id-row').hidden,true);
  assert.equal(ui.el('show-hud').disabled,true);
});

test('unbound popup hides agent ID and disables reminder',async()=>{
  const ui=createPopup();await ui.ready();
  assert.equal(ui.el('agent-id-row').hidden,true);
  assert.equal(ui.el('agent-token-row').hidden,true);
  assert.equal(ui.el('repeat-bootstrap').disabled,true);
  assert.equal(ui.el('copy-bootstrap').disabled,true);
});

test('popup can enable and disable per-agent scheduling and send a test wake',async()=>{
  const ui=createPopup({registered:true});await ui.ready();
  assert.equal(ui.el('schedule-section').hidden,false);
  assert.equal(ui.el('schedule-enabled').checked,false);
  ui.el('schedule-enabled').checked=true;
  ui.el('schedule-interval').value='15';
  ui.el('schedule-text').value='Check my assigned tasks';
  await ui.click('schedule-save');
  const save=ui.messages.find(m=>m.type==='network:schedule-set');
  assert.equal(save.schedule.intervalMinutes,15);
  assert.equal(save.schedule.enabled,true);
  assert.equal(save.schedule.text,'Check my assigned tasks');
  assert.equal(ui.el('schedule-run').disabled,false);
  await ui.click('schedule-run');
  assert.equal(ui.messages.some(m=>m.type==='network:schedule-run'),true);
  assert.equal(ui.el('schedule-info').textContent,'Пробуждение отправлено');
  ui.el('schedule-enabled').checked=false;
  await ui.click('schedule-save');
  assert.equal(ui.el('schedule-run').disabled,true);
  assert.equal(ui.messages.filter(m=>m.type==='network:schedule-set').length,2);
});

test('unbound chat cannot configure a schedule',async()=>{
  const ui=createPopup();await ui.ready();
  assert.equal(ui.el('schedule-section').hidden,true);
});

test('dashboard-only agent is selected and bound without migration or new registration',async()=>{
  const server={name:'Dashboard-Worker',role:'Developer',kind:'chatgpt',
    purpose:'Debugging',description:'Already created on server',
    agentId:'dashboard-uuid',chatUrl:null,active:false,source:'server'};
  const ui=createPopup({agents:[server]});await ui.ready();
  ui.setName(server.name);
  assert.match(ui.el('agent-source').textContent,/будет выдан отдельный токен/);
  await ui.click('start');
  assert.equal(ui.messages.some(x=>x.type==='network:migration-preview'),false);
  assert.equal(ui.messages.filter(x=>x.type==='network:start').length,1);
  assert.equal(ui.messages.find(x=>x.type==='network:start').profile.agentId,'dashboard-uuid');
});

test('non-ChatGPT catalog entry cannot be bound to a ChatGPT conversation',async()=>{
  const candidate={name:'Codex-Agent',role:'Developer',kind:'codex',
    purpose:'',description:'',agentId:'codex-uuid',chatUrl:null};
  const ui=createPopup({agents:[candidate]});await ui.ready();
  ui.setName(candidate.name);
  await ui.click('start');
  assert.equal(ui.messages.some(m=>m.type==='network:start'),false);
  assert.match(ui.el('status').textContent,/не предназначен для ChatGPT/);
});

test('popup manually refreshes the catalog and renders synchronization status',async()=>{
  const ui=createPopup();await ui.ready();
  const before=ui.messages.filter(m=>m.type==='network:available-agents').length;
  await ui.click('refresh-agents');
  const after=ui.messages.filter(m=>m.type==='network:available-agents').length;
  assert.equal(after,before+1);
  assert.match(ui.el('catalog-info').textContent,/Каталог/);
});

test('popup unlinks an existing agent only after confirmation',async()=>{
  const ui=createPopup({registered:true});await ui.ready();
  assert.equal(ui.el('unlink').disabled,false);
  await ui.click('unlink');
  assert.ok(ui.messages.some(m=>m.type==='network:unlink'));
  assert.equal(ui.el('unlink').disabled,true);
});

test('popup requires human confirmation to reclaim a remotely bound agent',async()=>{
  const candidate={name:'Unavailable-ChatGPT',role:'Developer',kind:'chatgpt',
    purpose:'',description:'',agentId:'rebind-agent',chatUrl:null};
  const ui=createPopup({agents:[candidate],bindConflictOnce:true});await ui.ready();
  ui.setName(candidate.name);
  await ui.click('start');
  const requests=ui.messages.filter(m=>m.type==='network:start');
  assert.equal(requests.length,2);
  assert.equal(requests[0].profile.rebind,undefined);
  assert.equal(requests[1].profile.rebind,true);
  assert.equal(requests[1].profile.agentId,candidate.agentId);
});

test('popup shows separate running job cards and removes completed jobs on refresh',async()=>{
  const jobs=[
    {name:'Timing',status:'running',createdAt:100,timeoutKnown:true,timeoutSeconds:120,deadlineAt:220},
    {name:'Another active',status:'running',createdAt:150,timeoutKnown:true},
    ...['succeeded','failed','cancelled','timed_out','lost'].map(status=>({
      name:'Terminal '+status,status,createdAt:100,finishedAt:110,timeoutKnown:true
    }))
  ];
  const p=createPopup({registered:true,jobs});
  await p.ready();
  const list=p.el('jobs-list');
  const text=list.textContent;
  assert.equal(list.children.length,2);
  assert.equal(list.children[0].className,'job-card');
  assert.equal(list.children[0].children[0].className,'job-name');
  assert.equal(list.children[0].children[2].children.length,8);
  assert.match(text,/Timing/);
  assert.ok(text.includes(new Date(100000).toLocaleString('ru-RU')));
  assert.match(text,/1 мин 15 сек/);
  assert.match(text,/Таймаут2 мин 0 сек/);
  assert.ok(text.includes(new Date(220000).toLocaleString('ru-RU')));
  assert.match(text,/Без ограничения/);
  assert.doesNotMatch(text,/Terminal/);
  jobs[0].status='succeeded';
  jobs[1].status='failed';
  await p.click('jobs-refresh');
  assert.equal(list.children.length,0);
  assert.equal(list.textContent,'Нет активных Jobs или недавних цепочек');
});

test('explicit picker selects a stopped agent without native datalist or typing',async()=>{
  const agent={...EXISTING,active:false,stopReason:'conversation_too_large'};
  const ui=createPopup({agents:[agent]});
  await ui.ready();
  const list=ui.el('known-agents');
  assert.equal(list.hidden,false);
  assert.equal(list.children.length,1);
  assert.match(list.children[0].textContent,/остановлен/);
  assert.equal(list.children[0].ariaPressed,'false');
  list.children[0].listeners.click();
  assert.equal(ui.el('name').value,agent.name);
  assert.equal(ui.el('role').value,agent.role);
  assert.equal(list.children[0].ariaPressed,'true');
  await ui.click('start');
  assert.equal(ui.el('migration-confirm').hidden,false);
  assert.equal(ui.messages.find(m=>m.type==='network:migration-preview').agentId,agent.agentId);
  assert.equal(ui.messages.some(m=>m.type==='network:migrate'),false);
});

test('explicit picker distinguishes empty catalog and hides choices in bound chat',async()=>{
  const empty=createPopup({agents:[]});
  await empty.ready();
  assert.match(empty.el('known-agents').textContent,/Нет доступных агентов/);
  assert.match(empty.el('catalog-info').textContent,/0/);
  const bound=createPopup({registered:true});
  await bound.ready();
  assert.equal(bound.el('known-agents').hidden,true);
});

test('popup displays and refreshes TODOs of the bound agent',async()=>{
  const todos=[{id:'t1',title:'Code',done:true},{id:'t2',title:'Tests',description:'/path/to/test.py',done:false}];
  const p=createPopup({registered:true,todos});
  await p.ready();
  const list=p.el('todo-list');
  assert.equal(p.el('todo-section').hidden,false);
  assert.match(list.textContent,/1 \/ 2 выполнено/);
  assert.match(list.textContent,/\/path\/to\/test\.py/);
  todos[1].done=true;
  await p.click('jobs-refresh');
  assert.match(list.textContent,/2 \/ 2 выполнено/);
});

test('Codex migration requires an explicit operator confirmation and uses exact preview',async()=>{
  const candidate={...EXISTING,kind:'codex',chatUrl:null,runtime:{
    agent_id:EXISTING.agentId,kind:'codex',generation:2,connected:false,codex_lease_id:null,
    chat_url:SOURCE,binding:null,chat_lease_id:null,codex_recovery_pending:false,
  }};
  for(const allowTakeover of [false,true]){
    const ui=createPopup({agents:[candidate],allowTakeover});await ui.ready();
    ui.setName(candidate.name);
    await ui.click('start');
    assert.equal(ui.messages.filter(m=>m.type==='network:runtime-migration-preview').length,1);
    const starts=ui.messages.filter(m=>m.type==='network:start');
    assert.equal(starts.length,allowTakeover?1:0);
    if(allowTakeover){
      assert.equal(starts[0].profile.agentId,candidate.agentId);
      assert.equal(starts[0].profile.runtimeMigration.generation,2);
      assert.equal(starts[0].profile.runtimeDestination,DEST);
    }
  }
});


test('V2 popup keeps current status above collapsed configuration and filters agent catalog',async()=>{
  const ui=createPopup({agents:[EXISTING,{...EXISTING,name:'Codex-Reviewer',agentId:'fixture-codex',kind:'codex',role:'Reviewer',chatUrl:null}]});
  await ui.ready();
  assert.equal(ui.el('overview-name').textContent,'Чат не привязан');
  assert.equal(ui.el('agent-settings').open,true);
  ui.el('agent-filter').value='codex';ui.el('agent-filter').listeners.input();
  const choices=ui.el('known-agents').children.filter(c=>c.value);
  assert.equal(choices.find(c=>c.value===EXISTING.name).hidden,true);
  assert.equal(choices.find(c=>c.value==='Codex-Reviewer').hidden,false);
  const bound=createPopup({registered:true});await bound.ready();
  assert.equal(bound.el('overview-name').textContent,'Existing-Worker');
  assert.equal(bound.el('agent-settings').open,false);
  assert.equal(bound.el('overview-bound').hidden,false);
  assert.equal(bound.el('start').hidden,true);
  assert.equal(bound.el('stop').hidden,false);
});
