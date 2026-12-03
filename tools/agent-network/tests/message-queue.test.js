const {test}=require('node:test');
const assert=require('node:assert/strict');
const {MessageQueues,MAX_ITEMS}=require('../extension/message-queue.js');

const A='https://chatgpt.com/c/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
const B='https://chatgpt.com/c/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';
function harness(){
  const stored={},tabs=new Map([[1,{id:1,url:A,status:'complete'}],[2,{id:2,url:B,status:'complete'}]]),
    states=new Map(),started=new Map(),arms=new Map(),sent=[],locks=new Set();
  let clock=10000,serial=0,sendHook=null;
  const session={
    async get(key){return structuredClone(key===null?stored:{[key]:stored[key]});},
    async set(value){Object.assign(stored,structuredClone(value));},
    async remove(key){delete stored[key];},
  };
  const deps={
    session,tab:async id=>structuredClone(tabs.get(id)),
    chatKey:url=>url?.startsWith('https://chatgpt.com/c/')?url:null,
    uuid:()=>String(++serial),now:()=>clock,lastStarted:id=>started.get(id)??-Infinity,
    probe:async id=>({state:states.get(id)||'idle'}),
    withSendLock:async(key,fn)=>{
      if(locks.has(key)){const e=Error('busy');e.code='CHAT_SEND_BUSY';throw e;}
      locks.add(key);try{return await fn();}finally{locks.delete(key);}
    },
    send:async(id,msg,options)=>{
      if(msg.type==='agent:queue-arm'){arms.set(id,msg.armId);return {ok:true};}
      if(msg.type==='agent:queue-disarm'){if(arms.get(id)===msg.armId)arms.delete(id);return {ok:true};}
      if(msg.type==='agent:send'){
        if(sendHook)return sendHook(id,msg,options);
        assert.equal(await h.q.authorize(id,msg.queueArmId,options.documentId,msg.url,msg.flightId),true);
        sent.push({id,text:msg.text,documentId:options.documentId});
        return {ok:true,submitted:true};
      }
      throw Error('unexpected');
    },
  };
  const h={stored,tabs,states,started,arms,sent,deps,q:new MessageQueues(deps),
    advance:ms=>clock+=ms,time:()=>clock,hook:fn=>sendHook=fn,
    add:(id,text)=>h.q.edit(id,'add',{text}),
    enable:id=>h.q.enable(id,tabs.get(id).url),
    tick:(id=1,arm=arms.get(id),doc='document-'+id)=>h.q.tick(id,arm,doc,tabs.get(id).url),
    status:id=>h.q.status(id),
  };
  return h;
}
test('disabled queues accept edits, reorder and deletion; independent tab queues',async()=>{
  const h=harness();
  const a=await h.add(1,'first');
  const b=await h.add(1,'second');
  await h.add(2,'other tab');
  await h.q.edit(1,'move',{id:b.items[1].id,direction:-1});
  await h.q.edit(1,'edit',{id:a.items[0].id,text:'changed'});
  assert.deepEqual((await h.status(1)).items.map(i=>i.text),['second','changed']);
  await h.q.edit(1,'delete',{id:b.items[1].id});
  assert.deepEqual((await h.status(1)).items.map(i=>i.text),['changed']);
  assert.deepEqual((await h.status(2)).items.map(i=>i.text),['other tab']);
  assert.equal((await h.status(1)).enabled,false);
  await h.tick(1,'fake');assert.equal(h.sent.length,0);
});
test('100-message limit is enforced even for concurrent additions',async()=>{
  const h=harness();
  const results=await Promise.allSettled(Array.from({length:MAX_ITEMS+1},(_,i)=>h.add(1,'msg '+i)));
  assert.equal(results.filter(r=>r.status==='fulfilled').length,100);
  assert.equal((await h.status(1)).items.length,100);
});
test('waits for idle, then for a real turn to start and finish before FIFO next',async()=>{
  const h=harness();await h.add(1,'one');await h.add(1,'two');await h.enable(1);
  for(const state of ['busy','draft','unknown']){h.states.set(1,state);await h.tick();}
  assert.equal(h.sent.length,0);
  h.states.set(1,'idle');await h.tick();
  assert.deepEqual(h.sent.map(x=>x.text),['one']);
  assert.equal((await h.status(1)).flight.stage,'awaiting');
  await h.tick();await h.tick();assert.equal(h.sent.length,1);
  h.states.set(1,'busy');await h.tick();
  assert.deepEqual((await h.status(1)).items.map(i=>i.text),['two']);
  assert.equal(await h.q.blocksExternal(A),true);
  await h.tick();assert.equal(h.sent.length,1);
  h.states.set(1,'idle');await h.tick();assert.equal(h.sent.length,1);
  await h.tick();assert.deepEqual(h.sent.map(x=>x.text),['one','two']);
});
test('quick generation observed only on network still advances, never counts prior request',async()=>{
  const h=harness();await h.add(1,'one');await h.add(1,'two');
  h.started.set(1,h.time()-1000);await h.enable(1);await h.tick();await h.tick();
  assert.equal((await h.status(1)).flight.stage,'awaiting');
  h.advance(100);h.started.set(1,h.time());await h.tick();
  assert.equal((await h.status(1)).flight.stage,'turn');
  await h.tick();await h.tick();assert.deepEqual(h.sent.map(x=>x.text),['one','two']);
});
test('reload invalidates the armed document but preserves queue contents; explicit re-enable required',async()=>{
  const h=harness();await h.add(1,'one');await h.enable(1);
  const old=h.arms.get(1);
  await h.q.disable(1,'Страница изменилась');
  h.q=new MessageQueues(h.deps); // MV3 worker restart
  assert.equal((await h.status(1)).enabled,false);
  assert.equal((await h.status(1)).items[0].text,'one');
  await h.tick(1,old,'new-document');assert.equal(h.sent.length,0);
  await h.enable(1);assert.notEqual(h.arms.get(1),old);
  await h.tick(1,old,'old-document');assert.equal(h.sent.length,0);
  await h.tick(1,h.arms.get(1),'new-document');
  assert.equal(h.sent[0].documentId,'new-document');
});
test('navigation disarms old URL, explicit enable must match current URL',async()=>{
  const h=harness();await h.add(1,'one');await h.enable(1);
  h.tabs.get(1).url=B;
  await h.q.tick(1,h.arms.get(1),'old-document',A);
  assert.equal(h.sent.length,0);
  // A loading/url event from Chrome disables on navigation.
  await h.q.disable(1,'Страница изменилась');
  await assert.rejects(h.q.enable(1,A),/Откройте существующий чат/);
  assert.equal((await h.status(1)).items[0].text,'one');
});
test('ambiguous acknowledgement pauses and retains item, no automatic replay',async()=>{
  const h=harness();const q=await h.add(1,'one');await h.enable(1);
  const arm=h.arms.get(1);
  h.hook(async()=>{throw Error('message port closed');});
  await h.tick();const state=await h.status(1);
  assert.equal(state.enabled,false);assert.equal(state.uncertainId,q.items[0].id);
  await h.tick(1,arm);await assert.rejects(h.enable(1),/неопределённую/);
  await assert.rejects(h.q.edit(1,'edit',{id:q.items[0].id,text:'one'}),/подтвердите/);
  await h.q.edit(1,'edit',{id:q.items[0].id,text:'one',resolve:true});
  assert.equal((await h.status(1)).uncertainId,null);
});
test('no confirmed turn pauses rather than silently losing or resending message',async()=>{
  const h=harness();await h.add(1,'one');await h.enable(1);await h.tick();
  h.advance(31000);await h.tick();const q=await h.status(1);
  assert.equal(q.enabled,false);assert.equal(q.items[0].text,'one');assert.ok(q.uncertainId);
});
test('disable while awaiting submit permission prevents click even with a stale arm',async()=>{
  const h=harness();await h.add(1,'one');await h.enable(1);
  let entered,release;const ready=new Promise(r=>entered=r),gate=new Promise(r=>release=r);
  h.hook(async(id,msg,options)=>{
    entered();await gate;
    assert.equal(await h.q.authorize(id,msg.queueArmId,options.documentId,msg.url,msg.flightId),false);
    return {ok:false,notSubmitted:true};
  });
  const send=h.tick();await ready;await h.q.disable(1);release();await send;
  assert.equal((await h.status(1)).enabled,false);
  assert.equal((await h.status(1)).items[0].text,'one');
});
test('other tab of the same chat cannot submit during queued turn',async()=>{
  const h=harness();h.tabs.get(2).url=A;
  await h.add(1,'one');await h.add(2,'two');await h.enable(1);await h.enable(2);
  await Promise.all([h.tick(1),h.tick(2)]);
  assert.equal(h.sent.length,1);
  await h.tick(2);assert.equal(h.sent.length,1);
});
test('close removes queue storage and other tab remains intact',async()=>{
  const h=harness();await h.add(1,'one');await h.add(2,'two');await h.enable(1);
  await h.q.removeTab(1);assert.equal(h.stored['messageQueue:1'],undefined);
  assert.equal((await h.status(2)).items[0].text,'two');
});
