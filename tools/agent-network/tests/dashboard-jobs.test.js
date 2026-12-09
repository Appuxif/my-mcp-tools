const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const dir=path.join(__dirname,'../dashboard');
const script=fs.readFileSync(path.join(dir,'dashboard-jobs.js'),'utf8');

function harness(){
  const elements=new Map(),listeners={},requests=[],classes=new Set();
  function el(tag){
    return {tag,textContent:'',children:[],open:false,disabled:false,events:{},
      append(...nodes){this.children.push(...nodes)},
      replaceChildren(...nodes){this.children=nodes},
      addEventListener(name,fn){this.events[name]=fn},
      focus(){},
      showModal(){this.open=true},
      close(){this.open=false;this.events.close?.()},
      getBoundingClientRect(){return {left:10,right:100,top:10,bottom:100}}};
  }
  const document={
    getElementById(id){if(!elements.has(id))elements.set(id,el('div'));return elements.get(id)},
    createElement:el,
    addEventListener(name,fn){listeners[name]=fn},
    body:{classList:{add:name=>classes.add(name),remove:name=>classes.delete(name)}}
  };
  const fetch=(url,options)=>new Promise(resolve=>requests.push({url:new URL(url),options,resolve}));
  vm.runInNewContext(script,{document,Date,URL,location:{origin:'http://127.0.0.1:8787'},fetch});
  const get=id=>document.getElementById(id);
  return {get,requests,classes,snapshot:data=>listeners['agent-network:snapshot']({detail:data}),
    open:detail=>listeners['agent-network:jobs-open']({detail}),
    click:id=>get(id).events.click(),
    answer:async(index,data,ok=true)=>{
      requests[index].resolve({ok,status:ok?200:500,json:async()=>data});
      await new Promise(resolve=>setImmediate(resolve));
    }};
}
const payload=(items=[],extra={})=>({items,total:items.length,running:0,page:1,pages:1,page_size:10,now:150,...extra});

test('compact overview and modal table preserve job timing, statuses, safe text and agent scope',async()=>{
  const h=harness();
  h.snapshot({agents:[{job_counts:{running:1,total:3}},{job_counts:{running:0,total:205}},{}]});
  assert.equal(h.get('jobs-count').textContent,'1 активных / 208');
  assert.equal(h.requests.length,0);
  h.click('jobs-open');
  assert.equal(h.get('jobs-dialog').open,true);
  assert.equal(h.requests[0].url.searchParams.get('agent_id'),null);
  assert.equal(h.requests[0].options.credentials,'same-origin');
  await h.answer(0,payload([
    {job_id:'2',name:'Active',agent_name:'Second',status:'running',created_at:90,exit_code:null,log_path:'/tmp/two',timeout_known:true,timeout_seconds:null,deadline_at:null},
    {job_id:'3',name:'Failed',status:'failed',created_at:110,finished_at:140,exit_code:7},
    {job_id:'1',name:'<script>bad</script>',status:'succeeded',created_at:100,finished_at:120,exit_code:0,log_path:'/tmp/one',timeout_known:true,timeout_seconds:120,deadline_at:220}
  ],{running:1}));
  const rows=h.get('jobs-body').children;
  assert.deepEqual(rows.map(r=>r.children[0].textContent),['Active','Failed','<script>bad</script>']);
  assert.equal(rows[0].children[1].textContent,'Second');
  assert.equal(rows[0].children[3].textContent,'—');
  assert.equal(rows[0].children[5].textContent,'1 мин 0 сек');
  assert.equal(rows[1].children[3].textContent,'7');
  assert.equal(rows[2].children[3].textContent,'0');
  assert.equal(rows[2].children[5].textContent,'20 сек');
  assert.equal(rows[2].children[8].children[0].textContent,'/tmp/one');
  assert.equal(rows[0].children[4].textContent,new Date(90000).toLocaleString('ru-RU'));
  assert.equal(rows[0].children[6].textContent,'Без ограничения');
  assert.equal(rows[0].children[7].textContent,'—');
  assert.equal(rows[1].children[6].textContent,'Неизвестно');
  assert.equal(rows[2].children[6].textContent,'2 мин 0 сек');
  assert.equal(rows[2].children[7].textContent,new Date(220000).toLocaleString('ru-RU'));
  h.click('jobs-close');
  assert.equal(h.classes.has('jobs-open'),false);
  h.snapshot({agents:[]});
  assert.equal(h.requests.length,1);
  h.open({agentId:'a&b',agentName:'Owner'});
  assert.equal(h.requests[1].url.searchParams.get('agent_id'),'a&b');
  assert.equal(h.get('jobs-title').textContent,'Jobs · Owner');
  await h.answer(1,payload());
  assert.equal(h.get('jobs-body').children[0].children[0].colSpan,9);
});

test('pager retains page during refresh, clamps after deletions, retries failure and ignores stale replies',async()=>{
  const h=harness();
  h.open({agentId:'a',agentName:'A'});
  await h.answer(0,payload([{name:'first'}],{total:21,pages:3}));
  assert.equal(h.get('jobs-next').disabled,false);
  h.click('jobs-next');
  assert.equal(h.requests[1].url.searchParams.get('page'),'2');
  h.snapshot({agents:[]});
  assert.equal(h.requests.length,2);
  await h.answer(1,payload([{name:'second'}],{total:21,page:2,pages:3}));
  h.snapshot({agents:[]});
  assert.equal(h.requests[2].url.searchParams.get('page'),'2');
  await h.answer(2,payload([{name:'clamped'}]));
  assert.equal(h.get('jobs-page').textContent,'1 / 1');
  assert.equal(h.get('jobs-next').disabled,true);
  h.click('jobs-refresh');
  await h.answer(3,{},false);
  assert.match(h.get('jobs-status').textContent,/Ошибка/);
  assert.equal(h.get('jobs-refresh').disabled,false);
  h.click('jobs-refresh');
  h.click('jobs-close');
  h.open({agentId:'b'});
  await h.answer(4,payload([{name:'stale'}]));
  assert.equal(h.get('jobs-body').children[0].children[0].textContent,'Загрузка…');
  await h.answer(5,payload([{name:'fresh'}]));
  assert.equal(h.get('jobs-body').children[0].children[0].textContent,'fresh');
});
test('history is outside the main page, shared with compact inspector',()=>{
  const html=fs.readFileSync(path.join(dir,'index.html'),'utf8');
  for(const id of ['jobs-count','jobs-body','jobs-dialog','jobs-open','jobs-prev','jobs-next'])
    assert.match(html,new RegExp('id="'+id+'"'));
  assert.ok(html.indexOf('</main>')<html.indexOf('id="jobs-body"'));
  assert.match(html,/<dialog id="jobs-dialog"/);
  assert.ok(html.indexOf('dashboard-jobs.js')<html.indexOf('/dashboard-assets/dashboard.js'));
  const dashboard=fs.readFileSync(path.join(dir,'dashboard.js'),'utf8');
  assert.match(dashboard,/agent-network:jobs-open/);
  assert.doesNotMatch(dashboard,/function renderJobs|for \(const job of jobs\)/);
});

test('dashboard history exposes step details and retains expanded chains on refresh',async()=>{
  const h=harness();
  h.click('jobs-open');
  const job={job_id:'chain',name:'Validation',status:'running',steps:[
    {position:1,name:'Lint',status:'failed',exit_code:3,log_path:'/tmp/lint.log'},
    {position:2,name:'Tests',status:'running',log_path:'/tmp/tests.log'}
  ]};
  await h.answer(0,payload([job],{running:1}));
  const details=h.get('jobs-body').children[0].children[0].children[0];
  assert.equal(details.tag,'details');
  assert.match(details.children[1].textContent,/Lint — Ошибка/);
  assert.equal(details.children[1].children[0].textContent,'/tmp/lint.log');
  details.open=true;details.events.toggle();
  h.click('jobs-refresh');await h.answer(1,payload([{...job,status:'failed'}]));
  assert.equal(h.get('jobs-body').children[0].children[0].children[0].open,true);
});
