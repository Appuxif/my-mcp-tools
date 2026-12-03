/* Tab-local, explicitly armed message queues. No Agent Network identity required. */
(() => {
  const MAX_ITEMS=100;
  const MAX_TEXT=100000;
  const TURN_START_TIMEOUT=30000;
  const prefix='messageQueue:';
  const empty=()=>({items:[],enabled:false,armId:null,url:null,flight:null,
    uncertainId:null,reason:'Очередь выключена'});
  const clone=value=>JSON.parse(JSON.stringify(value));
  class MessageQueues {
    constructor({session,tab,send,probe,lastStarted,chatKey,withSendLock,
      now=()=>Date.now(),uuid=()=>crypto.randomUUID()}) {
      Object.assign(this,{session,tab,send,probe,lastStarted,chatKey,withSendLock,now,uuid});
      this.writes=new Map();
      this.ticking=new Set();
      this.epochs=new Map();
    }
    async read(id) {
      if(!this.session) return empty();
      return (await this.session.get(prefix+id))[prefix+id]||empty();
    }
    mutate(id,fn) {
      if(!this.session) return Promise.reject(Error('Хранилище очередей недоступно'));
      const previous=this.writes.get(id)||Promise.resolve();
      const next=previous.catch(()=>{}).then(async()=>{
        const q=await this.read(id);
        const result=await fn(q);
        await this.session.set({[prefix+id]:q});
        return result===undefined?clone(q):result;
      });
      this.writes.set(id,next);
      void next.finally(()=>{if(this.writes.get(id)===next)this.writes.delete(id);}).catch(()=>{});
      return next;
    }
    epoch(id){return this.epochs.get(id)||0;}
    invalidate(id){this.epochs.set(id,this.epoch(id)+1);}
    pause(q,reason) {
      // A click with no acknowledgement may have reached ChatGPT. Never replay it.
      if(q.flight && ['sending','awaiting'].includes(q.flight.stage))
        q.uncertainId=q.flight.id;
      q.enabled=false;q.armId=null;q.flight=null;q.reason=reason;
    }
    async disable(id,reason='Очередь выключена') {
      this.invalidate(id);
      if(!this.session)return empty();
      const old=await this.read(id);
      if(!old.armId&&!old.flight&&!old.items.length&&!this.writes.has(id))return old;
      if(old.armId) void this.send(id,{type:'agent:queue-disarm',armId:old.armId}).catch(()=>{});
      const saved=await this.mutate(id,q=>{this.pause(q,reason);});
      return saved;
    }
    async removeTab(id) {
      await this.disable(id,'Вкладка закрыта');
      if(this.session)await this.session.remove(prefix+id);
      this.epochs.delete(id);
    }
    async status(id) {
      const q=await this.read(id);
      return {...clone(q),maxItems:MAX_ITEMS};
    }
    async edit(id,action,params={}) {
      return this.mutate(id,q=>{
        const index=q.items.findIndex(i=>i.id===params.id);
        if(action==='add'||action==='edit') {
          const text=typeof params.text==='string'?params.text:'';
          if(!text.trim()||text.length>MAX_TEXT)throw Error('Введите непустое сообщение (до 100 000 символов).');
          if(action==='add'){
            if(q.items.length>=MAX_ITEMS)throw Error('В очереди уже 100 сообщений.');
            q.items.push({id:this.uuid(),text});
          } else {
            if(index<0)throw Error('Сообщение не найдено.');
            if(q.flight?.id===params.id)throw Error('Сообщение уже отправляется.');
            if(q.uncertainId===params.id&&!params.resolve)
              throw Error('Сначала подтвердите, что сообщение нужно отправить повторно.');
            q.items[index].text=text;
            if(q.uncertainId===params.id)q.uncertainId=null;
          }
        } else if(action==='delete') {
          if(index<0)throw Error('Сообщение не найдено.');
          if(q.flight?.id===params.id)throw Error('Сообщение уже отправляется.');
          q.items.splice(index,1);
          if(q.uncertainId===params.id)q.uncertainId=null;
        } else if(action==='move') {
          if(index<0)throw Error('Сообщение не найдено.');
          const delta=params.direction===-1?-1:params.direction===1?1:0;
          const dest=index+delta;
          if(!delta||dest<0||dest>=q.items.length)return;
          if([q.items[index].id,q.items[dest].id].some(x=>x===q.flight?.id||x===q.uncertainId))
            throw Error('Нельзя перемещать сообщение с неопределённой отправкой.');
          [q.items[index],q.items[dest]]=[q.items[dest],q.items[index]];
        } else throw Error('Неизвестное действие очереди.');
      });
    }
    async enable(id,expectedUrl) {
      const epoch=this.epoch(id);
      const tab=await this.tab(id);
      if(!this.chatKey(tab?.url)||tab.url!==expectedUrl||tab.status==='loading')
        throw Error('Откройте существующий чат и повторите включение.');
      const armId=this.uuid();
      await this.mutate(id,q=>{
        if(q.uncertainId||q.flight)throw Error('Разрешите неопределённую отправку перед включением.');
        if(q.enabled)throw Error('Очередь уже включена.');
        if(this.epoch(id)!==epoch)throw Error('Страница изменилась.');
        q.enabled=true;q.armId=armId;q.url=tab.url;q.reason='Ожидание свободного чата';
      });
      try {
        const result=await this.send(id,{type:'agent:queue-arm',armId,url:tab.url});
        const latest=await this.tab(id);
        if(!result?.ok||this.epoch(id)!==epoch||latest?.url!==tab.url||latest.status==='loading')
          throw Error('Не удалось включить очередь в текущем документе.');
        return await this.status(id);
      } catch(error) {
        await this.mutate(id,current=>{
          if(current.armId===armId)this.pause(current,'Не удалось включить очередь');
        });
        void this.send(id,{type:'agent:queue-disarm',armId}).catch(()=>{});
        throw error;
      }
    }
    async blocksExternal(key) {
      if(!this.session)return false;
      const data=await this.session.get(null);
      return Object.entries(data).some(([k,q])=>k.startsWith(prefix)&&
        q?.enabled&&q.flight&&this.chatKey(q.url)===key);
    }
    async authorize(id,armId,documentId,url,flightId) {
      const epoch=this.epoch(id);
      const q=await this.read(id);
      const tab=await this.tab(id);
      const latest=await this.read(id);
      return !!(q.enabled&&q.armId===armId&&q.url===url&&
        q.flight?.stage==='sending'&&q.flight.id===flightId&&q.flight.documentId===documentId&&q.flight.epoch===epoch&&
        latest.enabled&&latest.armId===armId&&latest.flight?.id===flightId&&
        this.epoch(id)===epoch&&tab?.url===url&&tab.status!=='loading'&&this.ticking.has(id));
    }
    async tick(id,armId,documentId,url) {
      if(!this.session||!documentId)return {enabled:false};
      if(this.ticking.has(id)){
        const q=await this.read(id);
        return {enabled:q.enabled&&q.armId===armId&&q.url===url};
      }
      this.ticking.add(id);
      const epoch=this.epoch(id);
      const valid=q=>q.enabled&&q.armId===armId&&q.url===url&&this.epoch(id)===epoch;
      try {
        let q=await this.read(id);
        if(!valid(q))return {enabled:false};
        const tab=await this.tab(id);
        if(tab?.url!==url||tab.status==='loading'||!this.chatKey(url)){
          await this.disable(id,'Страница изменилась — включите очередь вручную');
          return {enabled:false};
        }
        // A worker restart in the middle of a send cannot prove whether it clicked.
        if(q.flight?.stage==='sending'){
          await this.disable(id,'Результат отправки неизвестен — проверьте чат');
          return {enabled:false};
        }
        const ready=await this.probe(id,url,documentId);
        if(!valid(await this.read(id)))return {enabled:false};
        if(q.flight){
          const f=q.flight;
          const last=this.lastStarted(id);
          const started=ready.state==='busy'||(last>=f.at&&last>(f.beforeStart??-Infinity));
          if(f.stage==='awaiting'&&started){
            await this.mutate(id,current=>{
              if(!valid(current)||current.flight?.id!==f.id)return;
              current.items=current.items.filter(item=>item.id!==f.id);
              current.flight={...f,stage:'turn'};
              current.reason='Сообщение отправлено; ожидание завершения ответа';
            });
          } else if(f.stage==='awaiting'&&this.now()-f.at>TURN_START_TIMEOUT){
            await this.disable(id,'Начало ответа не подтверждено — проверьте чат');
            return {enabled:false};
          } else if(f.stage==='turn'&&ready.state==='idle'){
            await this.mutate(id,current=>{
              if(valid(current)&&current.flight?.id===f.id){
                current.flight=null;current.reason='Ожидание свободного чата';
              }
            });
          }
          return {enabled:valid(await this.read(id))};
        }
        if(!q.items.length||ready.state!=='idle')return {enabled:true};
        // Lock shared with PUSH, schedules and manual bootstrap for this conversation.
        await this.withSendLock(this.chatKey(url),async()=>{
          q=await this.read(id);
          if(!valid(q)||q.flight||!q.items.length||await this.blocksExternal(this.chatKey(url)))return;
          const again=await this.probe(id,url,documentId);
          if(again.state!=='idle')return;
          const item=q.items[0],at=this.now(),beforeStart=this.lastStarted(id);
          let prepared=false;
          await this.mutate(id,current=>{
            if(!valid(current)||current.flight||current.items[0]?.id!==item.id||
               current.items[0].text!==item.text)return;
            current.flight={id:item.id,stage:'sending',at,documentId,epoch,
              beforeStart:Number.isFinite(beforeStart)?beforeStart:null};
            current.reason='Отправка сообщения…';prepared=true;
          });
          if(!prepared)return;
          if(!valid(await this.read(id)))return;
          let result;
          try {
            result=await this.send(id,{type:'agent:send',text:item.text,url,queueArmId:armId,flightId:item.id},
              {documentId});
          } catch(error) {
            // No fallback injection/retry: the old document might have clicked already.
            await this.mutate(id,current=>{
              if(current.flight?.id===item.id&&current.armId===armId)
                this.pause(current,'Результат отправки неизвестен — проверьте чат');
            });
            return;
          }
          await this.mutate(id,current=>{
            if(current.flight?.id!==item.id||current.armId!==armId)return;
            if(result?.ok&&result.submitted){
              current.flight={id:item.id,stage:'awaiting',at,
                beforeStart:Number.isFinite(beforeStart)?beforeStart:null};
              current.reason='Ожидание подтверждения начала ответа';
            } else if(result?.notSubmitted){
              current.flight=null;
              this.pause(current,'Отправка остановлена; проверьте редактор и включите очередь');
            } else {
              this.pause(current,'Отправка не подтверждена — проверьте чат');
            }
          });
        });
        return {enabled:valid(await this.read(id))};
      } catch(error) {
        // A competing send is a temporary condition, not a reason to replay.
        if(error?.code==='CHAT_SEND_BUSY')return {enabled:valid(await this.read(id))};
        await this.disable(id,'Проверка чата не удалась — включите очередь вручную');
        return {enabled:false};
      } finally {
        this.ticking.delete(id);
      }
    }
  }
  const api={MessageQueues,MAX_ITEMS};
  globalThis.AgentNetworkMessageQueue=api;
  if(typeof module!=='undefined')module.exports=api;
})();
