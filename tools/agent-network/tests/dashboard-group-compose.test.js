const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../dashboard/dashboard-interactions.js'),'utf8');
class Element {
  constructor(tag='div') {
    this.tag=tag; this.children=[]; this.listeners={}; this.value='';
    this.textContent=''; this.dataset={};this.style={}; this.classList={toggle(){}};
  }
  append(el){this.children.push(el);if(this.tag==='select'&&this.children.length===1)this.value=el.value;}
  replaceChildren(){this.children=[];if(this.tag==='select')this.value='';}
  addEventListener(name,fn){this.listeners[name]=fn;}
  focus(){this.focused=true;}
}
function harness() {
  const elements=new Map(),events={},requests=[],ticks=[];
  const get=id=>{
    if(!elements.has(id))elements.set(id,new Element(id==='dashboard-recipient'?'select':'div'));
    return elements.get(id);
  };
  const room={peer_id:'room-id',peer_name:'Review',peer_kind:'group',member_count:3};
  const message={message_id:'group-message',conversation_kind:'group',
    conversation_id:room.peer_id,conversation_name:room.peer_name,sender_id:'peer',
    sender_name:'Reviewer',body:'Question',created_at:1};
  let inbox={items:[message],rooms:[room]},resolveSend;
  const fetch=async(url,options)=>{
    const endpoint=new URL(url).pathname;
    if(endpoint==='/api/v1/dashboard-agent/inbox')return {ok:true,json:async()=>structuredClone(inbox)};
    if(endpoint==='/api/v1/dashboard-agent/send'){
      requests.push(JSON.parse(options.body));
      return new Promise(resolve=>{resolveSend=()=>resolve({ok:true,json:async()=>({message_id:'sent-id'})});});
    }
    return {ok:true,json:async()=>({page:1,pages:1,total:0,items:[],avg_ms:0})};
  };
  vm.runInNewContext(source,{
    document:{getElementById:get,createElement:tag=>new Element(tag),
      addEventListener(name,fn){events[name]=fn;}},
    localStorage:{getItem:()=>JSON.stringify({enabled:true,agent_id:'dash',token:'test-token',name:'Dashboard'}),
      setItem(){},removeItem(){}},
    fetch,URL,location:{origin:'http://127.0.0.1:8787'},
    crypto:{randomUUID:()=>String(requests.length+1)},console,
    setInterval:fn=>ticks.push(fn),Date
  });
  const flush=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
  return {get,events,requests,ticks,flush,setInbox:v=>inbox=v,finishSend:()=>resolveSend()};
}
test('group reply selects room, sends to room not author, preserves edits and drops revoked targets',async()=>{
  const h=harness();await h.flush();
  h.events['agent-network:snapshot']({detail:{agents:[{agent_id:'peer',name:'Reviewer'}]}});
  const field=h.get('dashboard-recipient'),draft=h.get('dashboard-message');
  assert.ok(field.children.some(el=>el.value==='room:room-id'));
  const reply=h.get('dashboard-inbox').children[0].children[2].children.find(el=>el.textContent==='Ответить в чат');
  assert.ok(reply);
  reply.listeners.click();
  assert.equal(field.value,'room:room-id');assert.equal(draft.focused,true);
  draft.value='Answer';
  const send=h.get('dashboard-compose').listeners.submit({preventDefault(){}});
  assert.deepEqual(h.requests[0],{conversation_id:'room-id',text:'Answer',client_message_id:'1'});
  draft.value='Next draft';draft.listeners.input();
  h.finishSend();await send;
  assert.equal(draft.value,'Next draft');
  h.setInbox({items:[],rooms:[]});h.ticks[0]();await h.flush();
  assert.equal(field.children.some(el=>el.value==='room:room-id'),false);
  assert.equal(field.value,'');assert.equal(draft.value,'Next draft');
  await h.get('dashboard-compose').listeners.submit({preventDefault(){}});
  assert.equal(h.requests.length,1);
});
