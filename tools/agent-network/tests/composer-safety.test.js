const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const code = fs.readFileSync(path.join(__dirname, '..', 'extension', 'content.js'), 'utf8');

function chat({
  voiceReady=false,voiceDisabled=false,voiceVisible=true,inputVisible=true,inputDisabled=false,attached=false,fileSelected=false,attachAfterInsert=false,text='',
  url='https://chatgpt.com/c/test',alertText='',alertVisible=true,alertAfterInsert='',chatEntries=[],virtualEntries=null,virtualTail=true,virtualLayout='rail',fastClock=false,buttonDisabled=false,clickClears=false,clickThrows=false,modernSubmit=false,outsideSubmit=false,insertTransform=value=>value,authorize=async()=>({ok:true,allowed:true}), countReply=async()=>({ok:true,counted:true})
}={}) {
  let listener, clicks=0,pagehide,clock=100000,busy=false;
  const docEvents={};
  const observers=[];
  const countReports=[];
  const virtualList={getBoundingClientRect(){return {height:20000,bottom:20000};}};
  const virtualWindow={parentElement:virtualList,getBoundingClientRect(){
    return {height:3000,bottom:virtualTail?20000:7000};
  }};
  function virtualTurns(){
    return (virtualEntries||[]).map(turn=>({
      parentElement:virtualWindow,
      querySelectorAll(selector){
        assert.equal(selector,'[data-accepted-prompt-id], [data-chatgpt-assistant-response][data-chatgpt-search-message-ids]');
        return turn.map(attrs=>({
          hasAttribute(name){return Object.hasOwn(attrs,name);},
          getAttribute(name){return attrs[name]??null;},
          get textContent(){throw Error('Message body must not be read');}
        }));
      }
    }));
  }

  const reports=[];
  const alert={textContent:alertText,getClientRects:()=>alertVisible?[{}]:[]};
  const timers=new Map();let timerId=0;
  const tray={childElementCount:attached ? 1 : 0, textContent:''};
  const file={files:fileSelected ? [{name:'private.pdf'}] : []};
  const voice={disabled:voiceDisabled,getAttribute(){return null;},getClientRects:()=>voiceVisible?[{}]:[]};
  const form={
    contains(element){return element===send;},
    querySelector(selector) {
      if (selector === '[data-composer-attachments]') return tray;
      return null;
    },
    querySelectorAll(selector) {
      if(selector.includes('button[aria-label="Start voice mode"]'))return voiceReady?[voice]:[];
      if(selector === 'input[type="file"]')return [file];
      if(selector === '#composer-submit-button' && !modernSubmit)return [send];
      if(selector === 'button[type="submit"]' && modernSubmit)return [send];
      return [];
    },
  };
  let input={
    value:undefined, innerText:text, textContent:text, disabled:inputDisabled,getClientRects:()=>inputVisible?[{}]:[],
    closest() { return form; },
    focus() {},
  };
  const send={disabled:buttonDisabled,getAttribute(){return null;},
    matches(selector){return selector==='#composer-submit-button' || selector==='form button[type="submit"]';},
    closest(){return this;},
    click(){
    clicks++;
    if(clickThrows)throw Error('Ambiguous click');
    if(clickClears)input.innerText='';
  }};
  const selection={removeAllRanges(){},addRange(){}};
  const globals={
    location:{href:url,pathname:new URL(url).pathname},
    document:{
      readyState:'complete',
      addEventListener(name,fn){docEvents[name]=fn;},
      querySelector(selector) {
        if (selector === '#prompt-textarea') return input;
        if (selector === '#composer-submit-button') return outsideSubmit?{click(){throw Error('Clicked unrelated button');}}:modernSubmit?null:send;
        return null;
      },
      querySelectorAll(selector) {
        if(selector==='[data-testid="stop-button"]'&&busy)return [{getClientRects:()=>[{}]}];
        if(selector==='[role="alert"]')return alert.textContent?[alert]:[];
        const virtualSelectors=selector.split(',').map(part=>part.trim());
        const rail=virtualSelectors.includes('main [data-rail-chat-transcript] [data-virtualized-turn]');
        const current=virtualSelectors.includes('main [data-chatgpt-conversation-selection-target] [data-virtualized-turn]');
        if((rail && ['rail','both'].includes(virtualLayout)) ||
           (current && ['current','both'].includes(virtualLayout)))return virtualTurns();

        if(selector==='main [data-message-author-role][data-message-id]')return chatEntries.map(item=>({
          getAttribute(name){return name==='data-message-author-role'?item.role:name==='data-message-id'?item.id:null;},
          closest(){return item.turn==null?null:{getAttribute(){return 'conversation-turn-'+item.turn;}};},
          get textContent(){throw Error('Message body must not be read');},
        }));
        return [];
      },
      documentElement:{},
      createRange(){return {selectNodeContents(){}};},
      execCommand(_command,_flag,value){if(attachAfterInsert) tray.childElementCount=1;if(alertAfterInsert)alert.textContent=alertAfterInsert;input.innerText=insertTransform(value);return true;},
    },
    chrome:{runtime:{onMessage:{addListener(fn){listener=fn;}},sendMessage:msg=>{if(msg.type==='network:conversation-exhausted'){reports.push(msg);return Promise.resolve({ok:true,stopped:true});}if(msg.type==='network:chat-count-changed'){countReports.push(msg);return countReply();}return authorize(msg);}}},
    MutationObserver:class {constructor(fn){observers.push(fn);}observe(){}},
    getSelection(){return selection;},
    HTMLTextAreaElement:class {},
    HTMLInputElement:class {},
    Event:class {},
    InputEvent:class {},
    ...(fastClock?{Date:{now:()=>clock}}:{}),
    setTimeout(fn,ms){if(fastClock){clock+=ms;queueMicrotask(fn);return 1;}return setTimeout(fn,ms);},
    setInterval(fn){timers.set(++timerId,fn);return timerId;},
    clearInterval(id){timers.delete(id);},
    addEventListener(name,fn){if(name==='pagehide')pagehide=fn;},
    Promise,
  };
  globals.globalThis=globals;
  vm.runInNewContext(code,globals);
  const run=message => new Promise(resolve => listener(message,null,resolve));
  return {
    run,clicks:()=>clicks,hide:()=>pagehide?.(),reports,
    changeAlert:value=>{alert.textContent=value;for(const fn of observers)fn();},
    countReports,async tickCount(){for(const fn of timers.values())fn();await new Promise(resolve=>setImmediate(resolve));},changeEntries:value=>{chatEntries=value;for(const fn of observers)fn();},
    changeVirtual:(value,tail=true)=>{virtualEntries=value;virtualTail=tail;for(const fn of observers)fn();},

    changeText:value=>{input.innerText=value;},
    editText(value){docEvents.beforeinput?.({target:input,isTrusted:true});input.innerText=value;},
    getText:()=>input.innerText,
    replaceEditor(){input={...input};},
    trustedSubmit(){docEvents.click?.({target:send,isTrusted:true});},
    trustedEnter(){docEvents.keydown?.({target:input,isTrusted:true,key:'Enter'});},
    enableButton(){send.disabled=false;},
    clearOnClick(){clickClears=true;},
    setBusy(value){busy=value;},
    advance(ms){clock+=ms;},
    attach(){tray.childElementCount=1;},
    navigate(value){globals.location.href=value;globals.location.pathname=new URL(value).pathname;},
    unrelated(messageType){
      let responded=false;
      const accepted=listener({type:messageType},null,()=>{responded=true;});
      return {accepted,responded};
    }
  };
}

test('wake refuses an attached file even when composer text is empty',async()=>{
  const page=chat({attached:true});
  const s=await page.run({type:'agent:probe'});
  assert.equal(s.state,'draft');
  assert.match(s.reason,/attachments/);
  const result=await page.run({type:'agent:send',text:'Wake',url:'https://chatgpt.com/c/test'});
  assert.equal(result.ok,false);
  assert.equal(page.clicks(),0);
});

test('selected file input blocks wake before upload chip is created',async()=>{
  const page=chat({fileSelected:true});
  assert.equal((await page.run({type:'agent:probe'})).state,'draft');
  assert.equal((await page.run({type:'agent:send',text:'Wake',url:'https://chatgpt.com/c/test'})).ok,false);
  assert.equal(page.clicks(),0);
});

test('a file attached while the wake text is being inserted blocks submit',async()=>{
  const page=chat({attachAfterInsert:true});
  assert.equal((await page.run({type:'agent:probe'})).state,'idle');
  const response=await page.run({type:'agent:send',text:'Wake',url:'https://chatgpt.com/c/test'});
  assert.equal(response.ok,false);
  assert.equal(page.clicks(),0);
});

test('plain idle composer without attachments is still wakeable',async()=>{
  const page=chat();
  assert.equal((await page.run({type:'agent:probe'})).state,'idle');
  const response=await page.run({type:'agent:send',text:'Wake',url:'https://chatgpt.com/c/test'});
  assert.equal(response.ok,true);
  assert.equal(page.clicks(),1);
});

test('ChatGPT composer content script does not steal HUD Start messages',()=>{
  const page=chat();
  const result=page.unrelated('network:hud-show');
  assert.equal(result.accepted,false);
  assert.equal(result.responded,false);
});

test('new blank ChatGPT chat accepts bootstrap ONLY when explicitly allowed',async()=>{
  const url='https://chatgpt.com/';
  const page=chat({url});
  assert.equal((await page.run({type:'agent:probe'})).state,'unknown');
  const blocked=await page.run({type:'agent:send',text:'Bootstrap',url});
  assert.equal(blocked.ok,false);
  assert.equal(page.clicks(),0);
  const allowed=await page.run({type:'agent:send',text:'Bootstrap',url,allowNewChat:true});
  assert.equal(allowed.ok,true,allowed.error);
  assert.equal(page.clicks(),1);
});

test('new project chat accepts bootstrap, but never overwrites an attached file',async()=>{
  const url='https://chatgpt.com/g/g-p-example-edu';
  const safe=chat({url});
  assert.equal((await safe.run({type:'agent:send',text:'Bootstrap',url,allowNewChat:true})).ok,true);
  assert.equal(safe.clicks(),1);
  const attached=chat({url,attached:true});
  assert.equal((await attached.run({type:'agent:send',text:'Bootstrap',url,allowNewChat:true})).ok,false);
  assert.equal(attached.clicks(),0);
});

test('allowNewChat cannot be used to bypass safety on existing conversations',async()=>{
  const url='https://chatgpt.com/c/test';
  const page=chat({url});
  const result=await page.run({type:'agent:send',text:'Bootstrap',url,allowNewChat:true});
  assert.equal(result.ok,false);
  assert.equal(page.clicks(),0);
});

test('ChatGPT project landing path /g/<project-id>/project accepts blank-chat bootstrap',async()=>{
  const url='https://chatgpt.com/g/g-p-example-edu/project';
  const page=chat({url});
  assert.equal((await page.run({type:'agent:probe'})).state,'unknown');
  const initial=await page.run({type:'agent:send',text:'Bootstrap',url});
  assert.equal(initial.ok,false,'ordinary wake must still reject new-chat landing pages');
  const result=await page.run({type:'agent:send',text:'Bootstrap',url,allowNewChat:true});
  assert.equal(result.ok,true,result.error);
  assert.equal(page.clicks(),1);
});

test('project new-chat landing preserves an existing draft and never sends migration bootstrap',async()=>{
  const url='https://chatgpt.com/g/g-p-example-edu/project';
  const page=chat({url,text:'unfinished text'});
  const result=await page.run({type:'agent:send',text:'Bootstrap',url,allowNewChat:true});
  assert.equal(result.ok,false);
  assert.match(result.error,/draft.*composer contains user text/i);
  assert.equal(page.clicks(),0);
});

test('queued message requires a live explicit arm and final permission',async()=>{
  const url='https://chatgpt.com/c/test';
  const page=chat({url});
  const msg={type:'agent:send',url,text:'First\nSecond',queueArmId:'arm-1',flightId:'item'};
  assert.equal((await page.run(msg)).ok,false);
  assert.equal((await page.run({type:'agent:queue-arm',url,armId:'arm-1'})).ok,true);
  assert.equal((await page.run(msg)).ok,true);
  assert.equal(page.clicks(),1);
  page.hide();
  assert.equal((await page.run({type:'agent:queue-state'})).armId,null);
  assert.equal((await page.run(msg)).ok,false);
  assert.equal(page.clicks(),1);
});
test('queue permission denial leaves editor untouched by submit',async()=>{
  const url='https://chatgpt.com/c/test';
  const page=chat({url,authorize:async()=>({ok:true,allowed:false})});
  await page.run({type:'agent:queue-arm',url,armId:'arm'});
  const result=await page.run({type:'agent:send',url,text:'Wake',queueArmId:'arm',flightId:'item'});
  assert.equal(result.ok,false);
  assert.equal(result.notSubmitted,true);
  assert.equal(page.clicks(),0);
});
test('a user draft edit during queue authorization prevents submitting changed text',async()=>{
  const url='https://chatgpt.com/c/test';
  let release,entered;
  const gate=new Promise(r=>release=r),ready=new Promise(r=>entered=r);
  const page=chat({url,authorize:async()=>{entered();await gate;return {ok:true,allowed:true};}});
  await page.run({type:'agent:queue-arm',url,armId:'arm'});
  const sending=page.run({type:'agent:send',url,text:'Wake',queueArmId:'arm',flightId:'item'});
  await ready;page.changeText('my draft');release();
  assert.equal((await sending).ok,false);
  assert.equal(page.clicks(),0);
});

const LIMIT_RU='Вы достигли максимальной длины этого обсуждения, но можете продолжить обсуждение, начав новый чат.';
const LIMIT_EN="You've reached the maximum length for this conversation, but you can keep talking by starting a new chat.";
test('visible RU/EN length alerts block probing and sending and notify background once',async()=>{
  for(const alertText of [LIMIT_RU,LIMIT_EN]){
    const page=chat({alertText});
    const probe=await page.run({type:'agent:probe'});
    assert.equal(probe.state,'exhausted');
    assert.equal(probe.reason,'conversation_too_large');
    const result=await page.run({type:'agent:send',url:'https://chatgpt.com/c/test',text:'Wake'});
    assert.equal(result.ok,false);
    assert.equal(result.code,'conversation_too_large');
    assert.equal(result.notSubmitted,true);
    assert.equal(page.clicks(),0);
    assert.equal(page.reports.length,1);
  }
});
test('hidden limit alerts and unrelated errors do not block an idle composer',async()=>{
  for(const page of [chat({alertText:LIMIT_RU,alertVisible:false}),chat({alertText:'Something went wrong'})]){
    assert.equal((await page.run({type:'agent:probe'})).state,'idle');
    assert.equal(page.reports.length,0);
  }
});
test('limit alert arriving after prompt insertion prevents click',async()=>{
  const page=chat({alertAfterInsert:LIMIT_RU});
  const result=await page.run({type:'agent:send',url:'https://chatgpt.com/c/test',text:'Wake'});
  assert.equal(result.ok,false);
  assert.equal(result.code,'conversation_too_large');
  assert.equal(page.clicks(),0);
});
test('DOM observer reports a manual submission limit without any probe',async()=>{
  const page=chat();
  page.changeAlert(LIMIT_RU);
  await new Promise(resolve=>setTimeout(resolve,140));
  assert.equal(page.reports.length,1);
  assert.equal(page.reports[0].type,'network:conversation-exhausted');
});

test('chat count snapshot reads only IDs, roles and optional turn indices',async()=>{
  const page=chat({chatEntries:[
    {id:'u1',role:'user',turn:2},
    {id:'a1',role:'assistant',turn:3},
    {id:'a1',role:'assistant',turn:3},
    {id:'tool1',role:'tool',turn:3},
    {id:'a2',role:'assistant',turn:null},
    {id:null,role:'assistant',turn:4},
  ]});
  const snapshot=await page.run({type:'agent:chat-count-snapshot'});
  assert.equal(snapshot.ready,true);
  assert.deepEqual(JSON.parse(JSON.stringify(snapshot.entries)),[
    {id:'u1',role:'user',turn:2},{id:'a1',role:'assistant',turn:3},{id:'a2',role:'assistant',turn:null}
  ]);
  assert.equal(page.countReports.length,1);
  assert.deepEqual(JSON.parse(JSON.stringify(page.countReports[0])),{
    type:'network:chat-count-changed',url:'https://chatgpt.com/c/test'
  });
  page.changeEntries([{id:'u1',role:'user',turn:2},{id:'a3',role:'assistant',turn:5}]);
  await new Promise(resolve=>setTimeout(resolve,400));
  assert.equal(page.countReports.length,2);
});
test('empty/loading or new chat transcript is not a baseline',async()=>{
  const empty=chat();
  assert.equal((await empty.run({type:'agent:chat-count-snapshot'})).ready,false);
  const blank=chat({url:'https://chatgpt.com/',chatEntries:[{id:'u1',role:'user',turn:0}]});
  assert.equal((await blank.run({type:'agent:chat-count-snapshot'})).ready,false);
});

const accepted=id=>({'data-accepted-prompt-id':id,'data-chatgpt-search-message-ids':id});
const assistant=ids=>({'data-chatgpt-assistant-response':'','data-chatgpt-search-message-ids':ids});
test('current virtualized ChatGPT layout extracts accepted user and assistant response IDs',async()=>{
  const page=chat({virtualEntries:[
    [accepted('u0'),assistant('a0 a0')],
    [accepted('u1'),assistant('a1 a1'),assistant('a2 a2')],
  ]});
  const snapshot=await page.run({type:'agent:chat-count-snapshot'});
  assert.equal(snapshot.source,'virtualized');
  assert.equal(snapshot.atTail,true);
  assert.equal(snapshot.ready,true);
  assert.deepEqual(JSON.parse(JSON.stringify(snapshot.entries)),[
    {id:'u0',role:'user',turn:null},{id:'a0',role:'assistant',turn:null},
    {id:'u1',role:'user',turn:null},{id:'a1',role:'assistant',turn:null},
    {id:'a2',role:'assistant',turn:null}
  ]);
  assert.equal(page.countReports.length,1);
  page.changeVirtual([[accepted('old'),assistant('older older')]],false);
  const history=await page.run({type:'agent:chat-count-snapshot'});
  assert.equal(history.atTail,false);
  page.changeVirtual([[accepted('u1'),assistant('a1 a1'),assistant('a2 a2')],
    [accepted('u2'),assistant('a3 a3')]],true);
  await new Promise(resolve=>setTimeout(resolve,400));
  assert.equal(page.countReports.length,2);
});

test('new selection-target transcript without rail marker counts only tail metadata',async()=>{
  const {baseline,observe,summary}=require('../extension/chat-counts.js');
  const page=chat({virtualLayout:'current',virtualTail:false,virtualEntries:[
    [accepted('u0'),assistant('a0 a0')],
  ]});
  let snapshot=await page.run({type:'agent:chat-count-snapshot'});
  assert.equal(snapshot.source,'virtualized');
  assert.equal(snapshot.ready,true);
  assert.equal(snapshot.atTail,false);
  assert.equal(baseline(snapshot),null);
  page.changeVirtual([[accepted('u1'),assistant('a1 a1')]],true);
  snapshot=await page.run({type:'agent:chat-count-snapshot'});
  const initial=baseline(snapshot,false,100);
  assert.equal(summary(initial).total,0);
  page.changeVirtual([[accepted('u1'),assistant('a1 a1')],
    [accepted('u2'),assistant('a2 a2')]],true);
  const updated=observe(initial,await page.run({type:'agent:chat-count-snapshot'}));
  assert.deepEqual(summary(updated),{user:1,assistant:1,total:2,startedAt:100,late:false});
  page.changeVirtual([[accepted('old'),assistant('older')]],false);
  assert.equal(observe(updated,await page.run({type:'agent:chat-count-snapshot'})),updated);
});

test('overlapping legacy and new transcript markers do not double count',async()=>{
  const page=chat({virtualLayout:'both',virtualEntries:[[accepted('u1'),assistant('a1 a1')]]});
  const snapshot=await page.run({type:'agent:chat-count-snapshot'});
  assert.equal(snapshot.source,'virtualized');
  assert.deepEqual(JSON.parse(JSON.stringify(snapshot.entries)),[
    {id:'u1',role:'user',turn:null},{id:'a1',role:'assistant',turn:null},
  ]);
});

const pushMsg={type:'agent:send',url:'https://chatgpt.com/c/test',text:'[Agent Network wake]\nTest wake',
  wakeId:'wake-1',retryWake:true};
const retryMsg={type:'agent:retry-wake',url:pushMsg.url,wakeId:pushMsg.wakeId};
test('disabled send leaves owned draft; retry sends exact original text when unlocked',async()=>{
  const page=chat({fastClock:true,buttonDisabled:true,clickClears:true});
  const first=await page.run(pushMsg);
  assert.equal(first.retryableWake,true);
  assert.equal(first.notSubmitted,true);
  assert.equal(page.getText(),pushMsg.text);
  assert.equal(page.clicks(),0);
  assert.equal((await page.run(retryMsg)).retryableWake,true);
  page.enableButton();
  const next=await page.run(retryMsg);
  assert.equal(next.submitted,true);
  assert.equal(page.clicks(),1);
  assert.equal(page.getText(),'');
  assert.equal((await page.run(retryMsg)).ok,false);
  assert.equal(page.clicks(),1);
});
test('ignored click is not treated as submitted and bounded recovery succeeds',async()=>{
  const page=chat({fastClock:true});
  const first=await page.run(pushMsg);
  assert.equal(first.ok,false);
  assert.equal(first.notSubmitted,false);
  assert.equal(first.retryableWake,true);
  assert.equal(page.clicks(),1);
  page.clearOnClick();
  assert.equal((await page.run(retryMsg)).submitted,true);
  assert.equal(page.clicks(),2);
});
test('persistent ignored clicks stop after three attempts; expiry also stops retries',async()=>{
  const page=chat({fastClock:true});
  await page.run(pushMsg);
  await page.run(retryMsg);
  await page.run(retryMsg);
  assert.equal((await page.run(retryMsg)).retryableWake,undefined);
  assert.equal(page.clicks(),3);
  const expired=chat({fastClock:true,buttonDisabled:true});
  await expired.run(pushMsg);
  expired.advance(300001);
  expired.enableButton();
  assert.equal((await expired.run(retryMsg)).ok,false);
  assert.equal(expired.clicks(),0);
});
test('drafts without owned insertion, edits, attachments, navigation and Stop cannot be retried',async()=>{
  const pasted=chat({fastClock:true,text:pushMsg.text});
  assert.equal((await pasted.run(retryMsg)).ok,false);
  assert.equal(pasted.clicks(),0);
  for(const change of [
    p=>{p.editText('user draft');p.editText(pushMsg.text);},
    p=>p.changeText('user draft'),p=>p.attach(),p=>p.navigate('https://chatgpt.com/c/other'),
    p=>p.hide(),p=>p.run({type:'agent:forget-wake',wakeId:pushMsg.wakeId}),
    p=>p.changeAlert('Request rejected'),
    p=>p.changeAlert(LIMIT_RU),
  ]){
    const page=chat({fastClock:true,buttonDisabled:true});
    assert.equal((await page.run(pushMsg)).retryableWake,true);
    await change(page);
    page.enableButton();
    assert.equal((await page.run(retryMsg)).ok,false);
    assert.equal(page.clicks(),0);
  }
});
test('wake retries recheck permission and draft after authorization',async()=>{
  let page;
  page=chat({fastClock:true,buttonDisabled:true,authorize:async()=>{
    page.editText('my own text');return {ok:true,allowed:true};
  }});
  await page.run(pushMsg);
  page.enableButton();
  assert.equal((await page.run(retryMsg)).ok,false);
  assert.equal(page.clicks(),0);
  const denied=chat({fastClock:true,buttonDisabled:true,authorize:async()=>({ok:true,allowed:false})});
  await denied.run(pushMsg);
  denied.enableButton();
  assert.equal((await denied.run(retryMsg)).ok,false);
  assert.equal(denied.clicks(),0);
});
test('generation after click or ambiguous exception never triggers another click',async()=>{
  const page=chat({fastClock:true});
  await page.run(pushMsg);
  page.setBusy(true);
  assert.equal((await page.run(retryMsg)).submitted,true);
  page.setBusy(false);
  assert.equal((await page.run(retryMsg)).ok,false);
  assert.equal(page.clicks(),1);
  const thrown=chat({fastClock:true,clickThrows:true});
  assert.equal((await thrown.run(pushMsg)).notSubmitted,false);
  assert.equal((await thrown.run(retryMsg)).ok,false);
  assert.equal(thrown.clicks(),1);
});

test('contenteditable whitespace normalization at insertion preserves exact rendered ownership',async()=>{
  const page=chat({fastClock:true,buttonDisabled:true,insertTransform:s=>s.replaceAll('\n','\n\n')});
  assert.equal((await page.run(pushMsg)).retryableWake,true);
  assert.equal(page.getText(),'[Agent Network wake]\n\nTest wake');
  page.enableButton();page.clearOnClick();
  assert.equal((await page.run(retryMsg)).submitted,true);
  const changed=chat({fastClock:true,buttonDisabled:true,insertTransform:s=>s.replace('Test','Other')});
  assert.equal((await changed.run(pushMsg)).ok,false);
  changed.enableButton();
  assert.equal((await changed.run(retryMsg)).ok,false);
  assert.equal(changed.clicks(),0);
});

const todoMsg={...pushMsg,wakeId:'todo-1',text:'[Agent Network TODO reminder]\nCheck TODOs',todoReminder:true,expectedComposerActivityAt:0};
const forgetTodo={type:'agent:forget-wake',wakeId:todoMsg.wakeId};
test('definitively cancelled never-clicked TODO draft is cleared, normal inbox PUSH can send',async()=>{
  let pendingInbox=false;
  const page=chat({fastClock:true,clickClears:true,authorize:async()=>{
    if(!pendingInbox){pendingInbox=true;return {ok:true,allowed:false};}
    return {ok:true,allowed:true};
  }});
  const result=await page.run(todoMsg);
  assert.equal(result.ok,false);
  assert.equal(page.clicks(),0);
  assert.equal(page.getText(),'');
  assert.equal((await page.run({type:'agent:probe'})).state,'idle');
  assert.equal((await page.run(pushMsg)).submitted,true);
  assert.equal(page.clicks(),1);
});
test('forget of a pending unchanged TODO cleans it before a regular PUSH',async()=>{
  const page=chat({fastClock:true,buttonDisabled:true,clickClears:true});
  assert.equal((await page.run(todoMsg)).retryableWake,true);
  assert.equal(page.getText(),todoMsg.text);
  await page.run(forgetTodo);
  assert.equal(page.getText(),'');
  page.enableButton();
  assert.equal((await page.run(pushMsg)).submitted,true);
});
test('TODO cancellation preserves user edits, restored text, attachments, navigation and attempted clicks',async()=>{
  for(const mutate of [
    p=>p.editText('my draft'),
    p=>{p.editText('changed');p.editText(todoMsg.text);},
    p=>p.changeText('different draft'),
    p=>p.attach(),
    p=>p.navigate('https://chatgpt.com/c/other'),
    p=>p.setBusy(true),
  ]){
    const page=chat({fastClock:true,buttonDisabled:true});
    await page.run(todoMsg);
    mutate(page);
    const before=page.getText();
    await page.run(forgetTodo);
    assert.equal(page.getText(),before);
    assert.equal(page.clicks(),0);
  }
  const page=chat({fastClock:true});
  assert.equal((await page.run(todoMsg)).notSubmitted,false);
  await page.run(forgetTodo);
  assert.equal(page.clicks(),1);
  assert.equal(page.getText(),todoMsg.text);
});
test('final denial preserves edited TODO text and ordinary PUSH drafts',async()=>{
  let page;
  page=chat({fastClock:true,authorize:async()=>{page.editText('user draft');return {ok:true,allowed:false};}});
  assert.equal((await page.run(todoMsg)).ok,false);
  assert.equal(page.getText(),'user draft');
  const normal=chat({fastClock:true,authorize:async()=>({ok:true,allowed:false})});
  assert.equal((await normal.run(pushMsg)).ok,false);
  assert.equal(normal.getText(),pushMsg.text);
  const ambiguous=chat({fastClock:true,authorize:async()=>({ok:true,allowed:false,discardTodo:false})});
  assert.equal((await ambiguous.run(todoMsg)).ok,false);
  assert.equal(ambiguous.getText(),todoMsg.text);
});

const forgetPush={type:'agent:forget-wake',wakeId:pushMsg.wakeId,discardWake:true};
const freshPush={...pushMsg,wakeId:'wake-next'};

test('normal PUSH retry exhaustion clears only a verified unchanged unconfirmed draft and next wake can send',async()=>{
  const page=chat({fastClock:true});
  const first=await page.run(pushMsg);
  assert.equal(first.unconfirmedClick,true);
  assert.equal((await page.run(retryMsg)).unconfirmedClick,true);
  assert.equal((await page.run(retryMsg)).unconfirmedClick,true);
  const stopped=await page.run(retryMsg);
  assert.equal(stopped.retryableWake,undefined);
  assert.equal(stopped.unconfirmedClick,true);
  assert.equal(page.clicks(),3);
  assert.equal(page.getText(),pushMsg.text);
  assert.equal((await page.run({...forgetPush,discardUnconfirmed:true})).discarded,true);
  assert.equal((await page.run({type:'agent:probe'})).state,'idle');
  page.clearOnClick();
  assert.equal((await page.run(freshPush)).submitted,true);
  assert.equal(page.clicks(),4);
});

test('never-clicked ordinary wake is discarded on definitive denial or worker expiry',async()=>{
  const denied=chat({fastClock:true,authorize:async()=>({ok:true,allowed:false,discardWake:true})});
  assert.equal((await denied.run(pushMsg)).ok,false);
  assert.equal(denied.getText(),'');
  assert.equal(denied.clicks(),0);
  const expired=chat({fastClock:true,buttonDisabled:true});
  await expired.run(pushMsg);
  expired.advance(300001);
  assert.equal((await expired.run({type:'agent:probe'})).state,'idle');
  assert.equal(expired.clicks(),0);
  const forgotten=chat({fastClock:true,buttonDisabled:true});
  await forgotten.run(pushMsg);
  assert.equal((await forgotten.run(forgetPush)).discarded,true);
  assert.equal(forgotten.getText(),'');
});

test('normal PUSH cleanup preserves unowned, edited, replaced, manually submitted and ambiguous drafts',async()=>{
  for(const mutate of [
    p=>{p.editText('changed');p.editText(pushMsg.text);},
    p=>p.replaceEditor(),
    p=>p.attach(),
    p=>p.navigate('https://chatgpt.com/c/other'),
    p=>p.trustedSubmit(),
    p=>p.trustedEnter(),
    p=>p.setBusy(true),
    p=>p.changeAlert('Request rejected'),
  ]){
    const page=chat({fastClock:true});
    await page.run(pushMsg);
    mutate(page);
    const before=page.getText();
    assert.equal((await page.run({...forgetPush,discardUnconfirmed:true})).discarded,false);
    assert.equal(page.getText(),before);
    assert.equal(page.clicks(),1);
  }
  const pasted=chat({fastClock:true,text:pushMsg.text});
  assert.equal((await pasted.run({...forgetPush,discardUnconfirmed:true})).discarded,false);
  assert.equal(pasted.getText(),pushMsg.text);
  const thrown=chat({fastClock:true,clickThrows:true});
  await thrown.run(pushMsg);
  assert.equal((await thrown.run({...forgetPush,discardUnconfirmed:true})).discarded,false);
  assert.equal(thrown.getText(),pushMsg.text);
  const observed=chat({fastClock:true});
  await observed.run(pushMsg);
  assert.equal((await observed.run({...forgetPush,discardWake:false,discardUnconfirmed:false})).discarded,false);
  assert.equal(observed.getText(),pushMsg.text);
  const notAuthorized=chat({fastClock:true});
  await notAuthorized.run(pushMsg);
  assert.equal((await notAuthorized.run(forgetPush)).discarded,false);
  assert.equal(notAuthorized.getText(),pushMsg.text);
});

test('transient alert before first click leaves ownership for bounded retry and scopes send to the active composer',async()=>{
  const page=chat({fastClock:true,alertAfterInsert:'Temporary alert',modernSubmit:true,outsideSubmit:true,clickClears:true});
  assert.equal((await page.run(pushMsg)).retryableWake,true);
  assert.equal(page.clicks(),0);
  page.changeAlert('');
  assert.equal((await page.run(retryMsg)).submitted,true);
  assert.equal(page.clicks(),1);
  assert.equal(page.getText(),'');
});

test('stale retry cannot revoke a different wake and late authorization cannot bypass expiry',async()=>{
  const page=chat({fastClock:true,buttonDisabled:true,clickClears:true});
  await page.run(freshPush);
  assert.equal((await page.run(retryMsg)).ok,false);
  page.enableButton();
  assert.equal((await page.run({...retryMsg,wakeId:freshPush.wakeId})).submitted,true);
  let late;
  late=chat({fastClock:true,authorize:async()=>{
    late.advance(300001);return {ok:true,allowed:true};
  }});
  assert.equal((await late.run(pushMsg)).ok,false);
  assert.equal(late.clicks(),0);
  assert.equal((await late.run(forgetPush)).discarded,true);
});


test('unacknowledged tail metadata retries without a mutation; accepted metadata is deduplicated',async()=>{
  let attempts=0;
  const tail=[[accepted('u1'),assistant('a1')]];
  const page=chat({virtualLayout:'current',virtualEntries:tail,fastClock:true,
    countReply:async()=>({ok:true,counted:++attempts>=3})});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(page.countReports.length,1);
  // Unrelated DOM mutations must not create a busy retry loop.
  page.changeVirtual(tail,true);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(page.countReports.length,1);
  await page.tickCount();
  assert.equal(page.countReports.length,2);
  await page.tickCount();
  assert.equal(page.countReports.length,3);
  await page.tickCount();
  assert.equal(page.countReports.length,3);
  // Scrolling through historical turns must not initialize a counter.
  page.changeVirtual([[accepted('old'),assistant('old-a')]],false);
  await page.tickCount();
  assert.equal(page.countReports.length,3);
  page.changeVirtual([...tail,[accepted('u2'),assistant('a2')]],true);
  await page.tickCount();
  assert.equal(page.countReports.length,4);
});


test('stale recovery uses positive visible enabled idle composer evidence only',async()=>{
  const page=chat({voiceReady:true});
  const probe=()=>page.run({type:'agent:probe'});
  assert.equal((await probe()).idleReady,true);
  page.setBusy(true);assert.equal((await probe()).state,'busy');
  assert.notEqual((await probe()).idleReady,true);
  page.setBusy(false);page.changeText('user draft');
  assert.equal((await probe()).state,'draft');assert.notEqual((await probe()).idleReady,true);
  page.changeText('');page.attach();assert.notEqual((await probe()).idleReady,true);
  for(const opts of [{}, {voiceReady:true,voiceDisabled:true}, {voiceReady:true,voiceVisible:false},
      {voiceReady:true,inputVisible:false},{voiceReady:true,inputDisabled:true}]){
    const state=await chat(opts).run({type:'agent:probe'});
    assert.equal(state.state,'idle');assert.equal(state.idleReady,false);
  }
});
