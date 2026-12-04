/* Administrator-only scheduled messages, never included in agent HUD. */
(() => {
  const $=id=>document.getElementById(id);
  const busy=new Set();
  let latest={items:[],total:0};
  function add(parent,tag,value='',className=''){
    const node=document.createElement(tag);
    node.textContent=String(value);
    if(className)node.className=className;
    parent.append(node);
    return node;
  }
  function render(){
    const body=$('scheduled-body');
    $('scheduled-count').textContent=latest.items.length===latest.total
      ?String(latest.total):latest.items.length+' / '+latest.total;
    body.replaceChildren();
    if(!latest.items.length){
      add(add(body,'tr'),'td','Нет запланированных сообщений.','table-empty').colSpan=5;
      return;
    }
    for(const item of latest.items){
      const row=add(body,'tr');
      add(row,'td',item.sender_name);
      add(row,'td',item.recipient_name);
      add(row,'td',new Date(item.deliver_at*1000).toLocaleString('ru-RU'));
      add(row,'td',item.preview,'scheduled-preview');
      const button=add(add(row,'td'),'button','Отменить','pager-button');
      button.type='button';
      button.disabled=busy.has(item.message_id);
      button.addEventListener('click',async()=>{
        if(busy.has(item.message_id)||!confirm('Отменить запланированное сообщение?'))return;
        busy.add(item.message_id);render();
        try{
          const url=new URL('/api/v1/dashboard/scheduled-messages/'+encodeURIComponent(item.message_id),location.origin);
          const response=await fetch(url.href,{method:'DELETE',credentials:'same-origin',cache:'no-store'});
          if(!response.ok)throw Error('HTTP '+response.status);
          if(latest.items.some(x=>x.message_id===item.message_id)){
            latest={items:latest.items.filter(x=>x.message_id!==item.message_id),total:Math.max(0,latest.total-1)};
          }
          $('scheduled-status').textContent='Сообщение отменено.';
        }catch(error){
          $('scheduled-status').textContent='Не удалось отменить сообщение: '+error.message;
        }finally{busy.delete(item.message_id);render();}
      });
    }
  }
  document.addEventListener('agent-network:snapshot',event=>{
    latest=event.detail.scheduled_messages||{items:[],total:0};
    render();
  });
})();
