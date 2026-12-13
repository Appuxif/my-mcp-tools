const {test} = require('node:test');
const assert = require('node:assert/strict');
const {summarize, ago, latestInteraction, jobTiming} = require('../extension/agent-status.js');

const snapshot = {
  agents: [
    {agent_id:'a',name:'Chopper-Developer',role:'Python developer',current_task:'Implement HUD',
      task_status:'working', online:true, active_mcp:true, last_mcp_activity:160, last_poll_at:130,
      last_wake_at:100, last_wake_result:'submitted', pending_messages:3,
      token_hash:'HASH_MUST_NOT_LEAK'},
    {agent_id:'b',name:'Chopper-Reviewer',role:'Reviewer',pending_messages:0},
    {agent_id:'c',name:'Agent C',pending_messages:1},
  ],
  channels:[{agent_id:'a',connected:1,state:'busy',last_seen:166,last_wake_result:'submitted'}],
  edges: [
    {source:'a',target:'b',recent_count:7,pending_count:1,last_message_at:155},
    {source:'b',target:'a',recent_count:4,pending_count:2,last_message_at:151},
    {source:'a',target:'c',recent_count:2,pending_count:0,last_message_at:120},
  ],
  recent: [
    {message_id:'m1',sender_id:'a',sender_name:'Chopper-Developer',recipient_id:'b',
      recipient_name:'Chopper-Reviewer',created_at:155,status:'acknowledged',body:'PRIVATE BODY'},
    {message_id:'m2',sender_id:'b',sender_name:'Chopper-Reviewer',recipient_id:'a',
      recipient_name:'Chopper-Developer',created_at:151,status:'pending',body:'PRIVATE BODY'},
  ],
  server:{now:170}
};

test('HUD summarizes only the selected agent and excludes tokens/bodies',()=>{
  const data=summarize(snapshot,'a');
  assert.equal(data.name,'Chopper-Developer');
  assert.equal(data.role,'Python developer');
  assert.equal(data.pending,3);
  assert.equal(data.sent24h,9);
  assert.equal(data.taskStatus,'working');
  assert.equal(data.task,'Implement HUD');
  assert.deepEqual(data.lastOutbound,{peer:'Chopper-Reviewer',time:155,status:'acknowledged',pending:1});
  assert.deepEqual(data.lastInbound,{peer:'Chopper-Reviewer',time:151,status:'pending',pending:2});
  assert.equal(data.lastMcp,160);
  assert.equal(data.lastWake,100);
  assert.equal(data.adapter.state,'busy');
  assert.equal(data.recent.length,2);
  const raw=JSON.stringify(data);
  assert.equal(raw.includes('HASH_MUST_NOT_LEAK'),false);
  assert.equal(raw.includes('PRIVATE BODY'),false);
  assert.equal(raw.includes('token'),false);
  assert.equal(summarize(snapshot,'non-existing-id'),null);
});

test('HUD picks latest outgoing even outside top 10 recent messages',()=>{
  const state=JSON.parse(JSON.stringify(snapshot));
  state.recent=[];
  const data=summarize(state,'a');
  assert.equal(data.lastOutbound.peer,'Chopper-Reviewer');
  assert.equal(data.lastOutbound.time,155);
  assert.equal(data.lastOutbound.status,null);
  assert.equal(data.lastInbound.status,null);
});

test('HUD marks sent count as a lower bound when the graph caps relationships at 100',()=>{
  const state={...snapshot,edges:Array.from({length:100}, (_,i) => ({
    source:'a',target:String(i),recent_count:1,last_message_at:i
  }))};
  const data=summarize(state,'a');
  assert.equal(data.sent24h,100);
  assert.equal(data.sentCountIsLowerBound,true);
});

test('HUD marks scoped edge truncation as an incomplete count',()=>{
  const data=summarize({...snapshot,edgesTruncated:true},'a');
  assert.equal(data.sentCountIsLowerBound,true);
});

test('HUD handles missing/empty metadata safely',()=>{
  const data=summarize({agents:[{agent_id:'a',name:'A'}]},'a');
  assert.equal(data.pending,0);
  assert.equal(data.sent24h,0);
  assert.equal(data.lastOutbound,null);
  assert.equal(data.lastInbound,null);
  assert.equal(data.adapter,null);
  assert.equal(data.lastMcp,null);
  assert.equal(data.taskStatus,'idle');
  assert.equal(summarize(null,'a'),null);
  assert.equal(latestInteraction({edges:[]},'a','out'),null);
});

test('time labels are relative and safely handle null timestamps',()=>{
  assert.equal(ago(null,100),'—');
  assert.equal(ago(0,100),'—');
  assert.equal(ago(99,100),'сейчас');
  assert.equal(ago(75,100),'25 сек');
  assert.equal(ago(35,100),'1 мин');
  assert.equal(ago(100,100),'сейчас');
  assert.equal(ago(100,3700),'1 ч');
  assert.equal(ago(100,86400+100),'1 д');
});

test('job timing preserves start, timeout, deadline and frozen terminal duration',()=>{
  const data=summarize({agents:[{agent_id:'a',jobs:[
    {name:'running',status:'running',created_at:100,timeout_known:true,timeout_seconds:180.5,deadline_at:280.5},
    {name:'done',status:'succeeded',created_at:100,finished_at:115,timeout_known:true,timeout_seconds:null},
    {name:'legacy',status:'lost',created_at:100,finished_at:103}
  ]}],server:{now:175}},'a');
  assert.equal(data.jobs.length,1,'extension projection excludes terminal jobs');
  const [run]=data.jobs;
  const done={status:'succeeded',createdAt:100,finishedAt:115,timeoutKnown:true,timeoutSeconds:null};
  const legacy={status:'lost',createdAt:100,finishedAt:103};
  assert.equal(jobTiming(run,175).elapsed,'1 мин 15 сек');
  assert.equal(jobTiming(run,175).start,new Date(100000).toLocaleString('ru-RU'));
  assert.equal(jobTiming(run,175).timeout,'3 мин 0.5 сек');
  assert.equal(jobTiming(run,175).deadline,new Date(280500).toLocaleString('ru-RU'));
  assert.equal(jobTiming(done,1000).elapsed,'15 сек');
  assert.equal(jobTiming(done,1000).timeout,'Без ограничения');
  assert.equal(jobTiming(legacy,1000).timeout,'Неизвестно');
  assert.equal(jobTiming(legacy,1000).deadline,'—');
  assert.equal(jobTiming({...run,timeoutSeconds:.2},175).timeout,'0.2 сек');
  assert.equal(jobTiming({status:'failed'},175).elapsed,'—');
});

test('activeJobs excludes every terminal state and malformed rows',()=>{
  const {activeJobs}=require('../extension/agent-status.js');
  const jobs=['running','succeeded','failed','cancelled','timed_out','lost','unknown']
    .map(status=>({status}));
  assert.deepEqual(activeJobs([...jobs,null,{}]),[jobs[0]]);
  assert.deepEqual(activeJobs(undefined),[]);
});

test('chain projection preserves step states and last three terminal chains, not commands or logs',()=>{
  const jobs=[
    {name:'Legacy active',status:'running'},
    {name:'Legacy finished',status:'succeeded'},
    {name:'Active chain',status:'running',steps:[
      {position:1,name:'Build',status:'succeeded',exit_code:0,fail_fast:true,command:'SECRET_COMMAND',log_path:'PRIVATE_PATH'},
      {position:2,name:'Lint',status:'failed',exit_code:3,fail_fast:false},
      {position:3,name:'Tests',status:'running'},
      {position:4,name:'Next',status:'queued'},
    ]},
    ...[1,4,2,3].map(n=>({name:'Finished '+n,status:'failed',finished_at:n,
      steps:[{position:1,name:'Check',status:'failed',exit_code:1}]})),
  ];
  const data=summarize({agents:[{agent_id:'a',jobs}]},'a');
  assert.deepEqual(data.jobs.map(j=>j.name),['Legacy active','Active chain','Finished 4','Finished 3','Finished 2']);
  const steps=data.jobs[1].steps;
  assert.equal(steps[1].exitCode,3);
  assert.equal(steps[1].failFast,false);
  assert.equal(JSON.stringify(data).includes('SECRET_COMMAND'),false);
  assert.equal(JSON.stringify(data).includes('PRIVATE_PATH'),false);
  const {stepProgress}=require('../extension/agent-status.js');
  assert.deepEqual(stepProgress(steps),{total:4,queued:1,running:1,succeeded:1,failed:1,skipped:0,cancelled:0});
});

test('group HUD activity counts each outgoing post once and merges latest directions',()=>{
  const data=summarize({agents:[{agent_id:'a',pending_messages:2}],
    edges:[{source:'a',target:'b',recent_count:3,last_message_at:10}],
    group_activity:{sent_count:1,last_outbound:{conversation_name:'Review',created_at:20,status:'pending'},
      last_inbound:{conversation_name:'Review',created_at:30,status:'acknowledged'},
      recent:[{sender_id:'b',conversation_name:'Review',created_at:30,status:'acknowledged'},
        {sender_id:'a',conversation_name:'Review',created_at:20,status:'pending'}]}},'a');
  assert.equal(data.sent24h,4);
  assert.equal(data.lastOutbound.peer,'💬 Review');
  assert.equal(data.lastInbound.peer,'💬 Review');
  assert.deepEqual(data.recent.map(x=>x.direction),['in','out']);
});

test('V2 presentation distinguishes runtime, task, job, draft and unavailable data',()=>{
  const model=AgentNetworkStatus.presentation;
  assert.equal(model({active:true,connected:true,ui:'busy',status:{taskStatus:'blocked',jobs:[{status:'running'}]}}).label,'Генерация');
  assert.equal(model({active:true,ui:'draft',status:{jobs:[{status:'running'}]}}).label,'Черновик');
  assert.equal(model({active:true,ui:'idle',status:{runningJobs:2}}).label,'Выполняет Job');
  assert.equal(model({active:true,ui:'idle',status:{taskStatus:'blocked'}}).label,'Ожидает');
  assert.equal(model({active:false,stopReason:'conversation_too_large',ui:'idle'}).tone,'danger');
  assert.equal(model({active:true,error:'offline',status:{pending:4}}).pending,4);
  assert.equal(model({active:true,error:'offline',ui:'idle'}).tone,'warning');
  assert.equal(model({active:false,ui:'busy'}).label,'Остановлен');
  assert.equal(model({active:true,ui:'unknown'}).pending,null);
  assert.deepEqual(model({status:{todos:[{done:true},{done:false}]}}).progress,{done:1,total:2});
});


test('jobActivity counts running jobs and running subjobs, not queued or terminal work',()=>{
  const {jobActivity}=require('../extension/agent-status.js');
  assert.deepEqual(jobActivity(undefined),{jobs:0,runningSteps:0,queuedSteps:0,total:0});
  assert.deepEqual(jobActivity([
    {status:'running',steps:[{status:'running'},{status:'queued'},{status:'failed'}]},
    {status:'running'},
    {status:'failed',steps:[{status:'running'}]},
  ]),{jobs:2,runningSteps:1,queuedSteps:1,total:3});
});
