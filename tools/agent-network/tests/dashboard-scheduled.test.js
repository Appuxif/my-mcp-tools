const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const root=path.join(__dirname,'../dashboard');
const source=fs.readFileSync(path.join(root,'dashboard-scheduled.js'),'utf8');
function harness({approve=true,ok=true}={}){
  const elements=new Map(),listeners={},requests=[];
  const el=tag=>({tag,textContent:'',children:[],listeners:{},append(...n){this.children.push(...n)},
    replaceChildren(...n){this.children=n},addEventListener(k,f){this.listeners[k]=f}});
  const document={createElement:el,getElementById(id){
    if(!elements.has(id))elements.set(id,el('div'));
    return elements.get(id);
  },addEventListener(k,f){listeners[k]=f}};
  vm.runInNewContext(source,{document,Date,URL,location:{origin:'http://127.0.0.1:8787'},
    confirm:()=>approve,fetch:async(url,options)=>{requests.push({url,options});return {ok,status:ok?200:409}}});
  return {render:data=>listeners['agent-network:snapshot']({detail:data}),requests,
    body:document.getElementById('scheduled-body'),status:document.getElementById('scheduled-status')};
}
const message={message_id:'id/1',sender_name:'A',recipient_name:'B',deliver_at:180,
  preview:'<img src=x onerror=alert(1)>'};
test('safe text, confirmed admin cancellation and empty state',async()=>{
  const h=harness();
  h.render({scheduled_messages:{items:[message],total:1}});
  assert.equal(h.body.children[0].children[3].textContent,message.preview);
  await h.body.children[0].children[4].children[0].listeners.click();
  assert.equal(h.requests.length,1);
  assert.equal(h.requests[0].url,'http://127.0.0.1:8787/api/v1/dashboard/scheduled-messages/id%2F1');
  assert.equal(h.requests[0].options.method,'DELETE');
  assert.equal(h.body.children[0].children[0].colSpan,5);
  assert.match(h.status.textContent,/отменено/);
});
test('declined cancellation does not write and server conflicts keep rows',async()=>{
  for(const options of [{approve:false},{ok:false}]){
    const h=harness(options);
    h.render({scheduled_messages:{items:[message],total:1}});
    await h.body.children[0].children[4].children[0].listeners.click();
    assert.equal(h.body.children[0].children[0].textContent,'A');
    assert.equal(h.requests.length,options.approve===false?0:1);
    if(options.ok===false)assert.match(h.status.textContent,/409/);
  }
});
test('scheduled section loads before snapshot polling and tolerates old server',()=>{
  const h=harness();h.render({});
  assert.equal(h.body.children[0].children[0].colSpan,5);
  const html=fs.readFileSync(path.join(root,'index.html'),'utf8');
  assert.ok(html.indexOf('dashboard-scheduled.js')<html.indexOf('/dashboard-assets/dashboard.js'));
});
