const {test}=require('node:test');
const assert=require('node:assert/strict');
const {page,bind,normalize}=require('../extension/ui-theme.js');

const flush=async()=>{for(let i=0;i<4;i++)await new Promise(resolve=>setImmediate(resolve));};
function storage(initial){
  const data={workspaceTheme:initial,agentNetworkHud:{theme:'system'},private:'fixture-secret'};
  const listeners=[];
  return {data,chrome:{storage:{local:{
    async get(key){assert.equal(key,'workspaceTheme');return {[key]:data[key]};},
    async set(update){
      assert.deepEqual(Object.keys(update),['workspaceTheme']);
      const oldValue=data.workspaceTheme;
      Object.assign(data,update);
      for(const notify of listeners)notify({workspaceTheme:{oldValue,newValue:data.workspaceTheme}},'local');
    },
  },onChanged:{addListener(fn){listeners.push(fn);}}}}};
}
function surface(chrome,withControl=true){
  const root={dataset:{}},listeners={};
  const control=withControl?{value:'',addEventListener(name,fn){listeners[name]=fn;}}:null;
  return {root,control,controller:page(chrome,root,control),
    change(theme){control.value=theme;listeners.change();}};
}

test('all trusted extension pages share one theme across windows and new instances',async()=>{
  const {data,chrome}=storage('dark');
  const popup=surface(chrome),side=surface(chrome),queue=surface(chrome,false),secondWindow=surface(chrome);
  const surfaces=[popup,side,queue,secondWindow];
  await Promise.all(surfaces.map(s=>s.controller.refresh()));
  for(const theme of ['light','system','dark']){
    (theme==='system'?side:popup).change(theme);
    await flush();
    for(const s of surfaces){
      assert.equal(s.root.dataset.theme,theme);
      if(s.control)assert.equal(s.control.value,theme);
    }
    assert.equal(data.workspaceTheme,theme);
  }
  const reopened=surface(chrome);await reopened.controller.refresh();
  assert.equal(reopened.root.dataset.theme,'dark');
  assert.deepEqual(data.agentNetworkHud,{theme:'system'});
  assert.equal(data.private,'fixture-secret');
});
test('stale initial read cannot override the newest user selection',async()=>{
  let release;
  const root={dataset:{}},control={value:'',addEventListener(_name,fn){this.change=fn;}};
  let stored='dark',first=true;
  const binding=bind({root,control,
    read:()=>first?(first=false,new Promise(resolve=>{release=resolve;})):Promise.resolve(stored),
    write:async value=>{stored=value;},subscribe(){}});
  const pending=binding.refresh();
  await flush();
  control.value='light';control.change();
  await flush();
  release('dark');await pending;
  assert.equal(root.dataset.theme,'light');
  assert.equal(control.value,'light');
  assert.equal(stored,'light');
});
test('rapid writes settle to latest choice, and invalid or missing values default to dark',async()=>{
  const {data,chrome}=storage(undefined);
  const a=surface(chrome),b=surface(chrome);
  await a.controller.refresh();await b.controller.refresh();
  assert.equal(a.root.dataset.theme,'dark');
  for(const v of ['light','system','dark','light'])a.change(v);
  await flush();
  assert.equal(data.workspaceTheme,'light');
  assert.equal(b.root.dataset.theme,'light');
  assert.equal(a.control.value,'light');
  for(const v of [undefined,null,{},'sepia',false])assert.equal(normalize(v),'dark');
});
