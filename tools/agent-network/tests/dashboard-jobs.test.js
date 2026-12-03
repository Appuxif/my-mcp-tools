const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const dir=path.join(__dirname,'../dashboard');
const script=fs.readFileSync(path.join(dir,'dashboard-jobs.js'),'utf8');

function harness(){
  const elements=new Map(), listeners={};
  function el(tag){
    return {tag,textContent:'',children:[],append(...nodes){this.children.push(...nodes)},
      replaceChildren(...nodes){this.children=nodes}};
  }
  const document={
    getElementById(id){if(!elements.has(id))elements.set(id,el('div'));return elements.get(id)},
    createElement:el,
    addEventListener(name,fn){listeners[name]=fn}
  };
  vm.runInNewContext(script,{document,Date});
  return {render:data=>listeners['agent-network:snapshot']({detail:data}),
    body:document.getElementById('jobs-body'),count:document.getElementById('jobs-count')};
}

test('overview renders all agents, active first, terminal exit codes and paths, using text only',()=>{
  const h=harness();
  h.render({server:{now:150},agents:[
    {name:'First',jobs:[{job_id:'1',name:'<script>bad</script>',status:'succeeded',created_at:100,finished_at:120,exit_code:0,log_path:'/tmp/one',timeout_known:true,timeout_seconds:120,deadline_at:220}]},
    {name:'Second',jobs:[{job_id:'2',name:'Active',status:'running',created_at:90,exit_code:null,log_path:'/tmp/two',timeout_known:true,timeout_seconds:null,deadline_at:null},
      {job_id:'3',name:'Failed',status:'failed',created_at:110,finished_at:140,exit_code:7}]},
    {name:'Old server agent'}
  ]});
  assert.equal(h.count.textContent,'1 активных / 3');
  const rows=h.body.children;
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
  h.render({server:{now:200},agents:[{name:'A',jobs:[
    {name:'Active',status:'running',created_at:90},
    {name:'Done',status:'succeeded',created_at:100,finished_at:120}
  ]}]});
  assert.equal(h.body.children[0].children[5].textContent,'1 мин 50 сек');
  assert.equal(h.body.children[1].children[5].textContent,'20 сек');
  h.render({agents:[]});
  assert.equal(h.count.textContent,'0 активных / 0');
  assert.equal(h.body.children.length,1);
  assert.equal(h.body.children[0].children[0].colSpan,9);
});
test('overview markup is registered before initial snapshot polling',()=>{
  const html=fs.readFileSync(path.join(dir,'index.html'),'utf8');
  for(const id of ['jobs-count','jobs-body'])assert.match(html,new RegExp('id="'+id+'"'));
  assert.ok(html.indexOf('dashboard-jobs.js')>=0);
  assert.ok(html.indexOf('dashboard-jobs.js')<html.indexOf('/dashboard-assets/dashboard.js'));
});
