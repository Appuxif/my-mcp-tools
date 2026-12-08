/* Local session counters. IDs and roles only, no conversation content. */
(() => {
  const validId=id=>typeof id==='string' && id.length>0 && id.length<=200;
  function entries(snapshot) {
    if(!snapshot?.ready || !Array.isArray(snapshot.entries))return null;
    const unique=new Map();
    for(const item of snapshot.entries) {
      if(!validId(item?.id)||!['user','assistant'].includes(item.role))continue;
      const key=item.role+':'+item.id;
      unique.set(key,{key,role:item.role,
        turn:Number.isSafeInteger(item.turn)&&item.turn>=0?item.turn:null});
    }
    return unique.size?[...unique.values()]:null;
  }
  function baseline(snapshot,late=false,at=Date.now()) {
    if(snapshot?.source==='virtualized' && snapshot.atTail!==true)return null;
    const items=entries(snapshot);
    if(!items)return null;
    const turns=items.map(i=>i.turn).filter(i=>i!==null);
    return {startedAt:at,late,baseline:items.map(i=>i.key),
      baselineTurn:turns.length?Math.max(...turns):null,
      counted:[],user:0,assistant:0};
  }
  function observe(session,snapshot,at=Date.now()) {
    const items=entries(snapshot);
    if(!items)return session||null;
    if(!session)return baseline(snapshot,true,at);
    if(snapshot.source==='virtualized' && snapshot.atTail!==true)return session;
    const prior=new Set(session.baseline),counted=new Set(session.counted);
    const known=new Set([...prior,...counted]);
    // Ignore older messages loaded lazily above the baseline tail. When
    // turn numbers aren't available, require a previously observed anchor.
    let anchor=-1;
    for(let i=0;i<items.length;i++)if(prior.has(items[i].key))anchor=i;
    if(anchor<0) {
      for(let i=0;i<items.length;i++)if(counted.has(items[i].key)){anchor=i;break;}
    }
    // A completely disjoint virtualized tail may contain historical
    // messages (e.g. branch switch) or new messages missed while the
    // viewport was away. Do not guess. Adopt its IDs as an excluded
    // baseline and continue counting future messages, flagging the gap.
    if(snapshot.source==='virtualized' && anchor<0 &&
       items.every(item=>!known.has(item.key))) {
      return {...session,baseline:[...session.baseline,...items.map(i=>i.key)],gap:true};
    }
    let user=session.user,assistant=session.assistant,changed=false;
    const additional=[];
    for(let i=0;i<items.length;i++){
      const item=items[i];
      if(known.has(item.key))continue;
      if(item.turn!==null && session.baselineTurn!==null) {
        if(item.turn<session.baselineTurn || (item.turn===session.baselineTurn && (anchor<0||i<=anchor)))continue;
      } else if(i<=anchor || anchor<0)continue;
      additional.push(item.key);
      if(item.role==='user')user++;else assistant++;
      changed=true;
    }
    if(!changed)return session;
    return {...session,counted:[...session.counted,...additional],user,assistant};
  }
  function summary(session) {
    return session?{user:session.user,assistant:session.assistant,
      total:session.user+session.assistant,startedAt:session.startedAt,late:session.late,
      ...(session.gap?{gap:true}:{})}:null;
  }
  const api={baseline,observe,summary};
  globalThis.AgentNetworkChatCounts=api;
  if(typeof module!=='undefined')module.exports=api;
})();
