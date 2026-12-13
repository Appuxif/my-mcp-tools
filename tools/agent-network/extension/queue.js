/* The action popup navigates to this view; queue data lives in the service worker. */
(() => {
  const $=id=>document.getElementById(id);
  let tabId,url='',canEnable=false,queue=null,editing=null,busy=false,refreshing=false;
  let renderSignature='';
  const error=text=>{$('error').textContent=text;$('error').hidden=!text;};
  async function request(type,extra={}) {
    const response=await chrome.runtime.sendMessage({type,tabId,...extra});
    if(!response?.ok)throw Error(response?.error||'Ошибка расширения');
    return response;
  }
  function updateControls(){
    $('enabled').checked=!!queue?.enabled;
    $('enabled').disabled=busy||!queue||(!queue.enabled&&(!canEnable||!!queue.uncertainId));
    const item=editing&&queue?.items.find(i=>i.id===editing);
    $('save').disabled=busy||!queue||!$('text').value.trim()||
      (editing?(!item||queue.flight?.id===editing):queue.items.length>=100);
    $('cancel').disabled=busy;
    $('save').textContent=editing?'Сохранить':'Добавить в очередь';
    $('cancel').hidden=!editing;
    $('text-label').textContent=editing?'Редактировать сообщение':'Новое сообщение';
  }
  function resetEdit(){editing=null;$('text').value='';updateControls();}
  function button(label,title,disabled,fn){
    const b=document.createElement('button');
    b.type='button';b.textContent=label;b.title=title;b.setAttribute('aria-label',title);
    b.disabled=disabled;
    b.addEventListener('click',fn);
    return b;
  }
  function render(){
    if(!queue)return;
    $('count').textContent=queue.items.length+' / 100';
    $('status').textContent=queue.reason||'';
    $('target').textContent=url;
    $('empty').hidden=queue.items.length!==0;
    updateControls();
    // Do not rebuild a stable list on each poll (preserves scroll and focus).
    const signature=JSON.stringify([queue.items,queue.flight,queue.uncertainId,busy]);
    if(signature===renderSignature)return;
    renderSignature=signature;
    $('items').replaceChildren();
    queue.items.forEach((item,index)=>{
      const row=document.createElement('article');row.className='item';
      const head=document.createElement('header');
      head.textContent=(index+1)+'. '+(queue.uncertainId===item.id
        ?'Отправка не подтверждена':queue.flight?.id===item.id?'Отправляется…':'Ожидает');
      if(queue.uncertainId===item.id)head.className='warn';
      else if(queue.flight?.id===item.id)head.className='sending';
      const text=document.createElement('p');text.textContent=item.text;
      const actions=document.createElement('div');actions.className='actions';
      const locked=busy||queue.flight?.id===item.id;
      const uncertain=queue.uncertainId===item.id;
      const movable=other=>other&&queue.flight?.id!==other.id&&queue.uncertainId!==other.id;
      actions.append(
        button('↑','Переместить выше',locked||uncertain||!movable(queue.items[index-1]),
          ()=>mutate('move',{id:item.id,direction:-1})),
        button('↓','Переместить ниже',locked||uncertain||!movable(queue.items[index+1]),
          ()=>mutate('move',{id:item.id,direction:1})),
        button('Изменить','Редактировать сообщение',locked,()=>{
          if(editing&&editing!==item.id&&!confirm('Отменить несохранённые изменения?'))return;
          editing=item.id;$('text').value=item.text;updateControls();$('text').focus();
        }),
        button('Удалить','Удалить сообщение',locked,()=>{
          if(uncertain&&!confirm('Удалить сообщение с неизвестным результатом отправки?'))return;
          mutate('delete',{id:item.id});
        })
      );
      if(uncertain){
        const hint=document.createElement('p');hint.className='hint warn';
        hint.textContent='Проверьте чат. Удалите сообщение, если оно уже отправилось, или явно подтвердите повторную отправку при сохранении.';
        row.append(head,text,hint,actions);
      }else row.append(head,text,actions);
      $('items').append(row);
    });
  }
  async function refresh(){
    if(refreshing||busy||tabId==null)return;
    refreshing=true;
    try{
      const result=await request('queue:status');
      if(!busy){queue=result.queue;url=result.url;canEnable=result.canEnable;render();}
    }catch(e){error(String(e.message||e));}
    finally{refreshing=false;}
  }
  async function perform(fn){
    if(busy)return false;
    busy=true;error('');render();
    try{const r=await fn();queue=r.queue;return true;}
    catch(e){error(String(e.message||e));return false;}
    finally{busy=false;render();void refresh();}
  }
  async function mutate(action,params){
    const ok=await perform(()=>request('queue:edit',{action,...params}));
    if(ok&&editing===params.id&&action==='delete')resetEdit();
    return ok;
  }
  document.addEventListener('DOMContentLoaded',async()=>{
    void AgentNetworkTheme.page(chrome,document.documentElement,null,e=>error(String(e.message||e))).refresh();
    const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
    if(!Number.isInteger(tab?.id)){error('Не удалось определить вкладку');return;}
    tabId=tab.id;
    $('text').addEventListener('input',updateControls);
    $('cancel').addEventListener('click',resetEdit);
    $('enabled').addEventListener('change',async()=>{
      const desired=$('enabled').checked;
      await perform(()=>request(desired?'queue:enable':'queue:disable',
        desired?{expectedUrl:url}:{}));
    });
    $('save').addEventListener('click',async()=>{
      const id=editing,text=$('text').value;
      const resolve=!!id&&queue?.uncertainId===id;
      if(resolve&&!confirm('Повторная отправка может создать дубликат. Вы проверили чат и хотите отправить это сообщение снова?'))return;
      const ok=await mutate(id?'edit':'add',{id,text,resolve});
      if(ok)resetEdit();
    });
    await refresh();
    setInterval(()=>void refresh(),1000);
  });
})();
