const { test } = require('node:test');
const assert = require('node:assert/strict');
const { TrafficTracker, completionRequest, conversationLimitResponse, combineState } = require('../extension/network-state.js');

const request = (requestId, path = '/backend-api/f/conversation', tabId = 3) => ({
  url: 'https://chatgpt.com' + path,
  method: 'POST',
  requestId,
  tabId,
});

test('only exact completion requests count as generation', () => {
  assert.equal(completionRequest(request('1')), true);
  assert.equal(completionRequest(request('2', '/backend-api/conversation')), true);
  assert.equal(completionRequest(request('3', '/backend-api/f/conversation/prepare')), false);
  assert.equal(completionRequest(request('4', '/backend-api/conversations')), false);
  assert.equal(completionRequest(request('5', '/realtime/wm')), false);
  assert.equal(completionRequest({...request('6'), method:'GET'}), false);
  assert.equal(completionRequest({...request('7'), url:'https://evil.example/backend-api/f/conversation'}), false);
});

test('requests are isolated per tab and independently tracked', () => {
  const tracker = new TrafficTracker({ settleMs: 100, staleMs: 1000 });
  tracker.started(request('a'), 1000);
  tracker.started(request('b'), 1010);
  tracker.started(request('c', '/backend-api/f/conversation', 4), 1015);
  assert.deepEqual(tracker.snapshot(3, 1016), { phase: 'running', activeRequests: 2 });
  tracker.finished(request('a'), 1020);
  assert.equal(tracker.snapshot(3, 1021).activeRequests, 1);
  tracker.finished(request('b'), 1030);
  assert.equal(tracker.snapshot(3, 1050).phase, 'settling');
  assert.equal(tracker.snapshot(3, 1135).phase, 'idle');
  assert.equal(tracker.snapshot(4, 1135).phase, 'running');
});

test('network overrides stale DOM but does not erase draft', () => {
  assert.equal(combineState('idle', {phase: 'running'}).state, 'busy');
  assert.equal(combineState('idle', {phase: 'settling'}).state, 'busy');
  assert.equal(combineState('draft', {phase: 'idle'}).state, 'draft');
  assert.equal(combineState('busy', {phase: 'idle'}).state, 'busy');
  assert.equal(combineState('idle', {phase: 'unknown'}).state, 'unknown');
});

test('stale in-flight request cannot accidentally mark agent idle', () => {
  const t = new TrafficTracker({staleMs:100, settleMs:20});
  t.started(request('x'), 200);
  assert.equal(t.snapshot(3, 301).phase, 'unknown');
  t.clear(3);
  assert.equal(t.snapshot(3, 301).phase, 'idle');
});

test('only 413 on exact completion POST is a network limit signal',()=>{
  assert.equal(conversationLimitResponse({...request('1'),statusCode:413}),true);
  assert.equal(conversationLimitResponse({...request('2','/backend-api/conversation'),statusCode:413}),true);
  assert.equal(conversationLimitResponse({...request('3','/backend-api/f/conversation/prepare'),statusCode:413}),false);
  assert.equal(conversationLimitResponse({...request('4'),method:'GET',statusCode:413}),false);
  assert.equal(conversationLimitResponse({...request('5'),statusCode:429}),false);
  assert.equal(conversationLimitResponse({...request('6'),statusCode:200}),false);
});
test('conversation exhaustion takes precedence over network busy or settling',()=>{
  for(const phase of ['running','settling','idle','unknown'])
    assert.equal(combineState('exhausted',{phase}).state,'exhausted');
});

const ready = {ok:true,state:'idle',idleReady:true,url:'https://chatgpt.com/c/ready',composerActivityAt:0};
test('stale recovery requires sustained positive idle and preserves submission evidence',()=>{
  const t=new TrafficTracker({staleMs:100,recoveryMs:60,maxProbeGapMs:45});
  t.started(request('lost'),100);t.started(request('lost-2'),110);
  t.started(request('other','/backend-api/f/conversation',4),100);
  assert.equal(t.observeIdle(3,ready,200),false,'newer request is not stale');
  for(const at of [220,240,260])assert.equal(t.observeIdle(3,ready,at),false);
  assert.equal(t.observeIdle(3,ready,280),true);
  assert.deepEqual(t.snapshot(3,280),{phase:'idle',activeRequests:0});
  assert.equal(t.lastStarted(3),110);
  assert.deepEqual(t.snapshot(4,280),{phase:'unknown',activeRequests:1});
});
test('stale recovery evidence resets on gaps, clock rewind, busy, drafts, unknown, URL or activity changes',()=>{
  for(const interruption of [
    {at:300,dom:ready}, {at:190,dom:ready},
    {at:230,dom:{...ready,state:'busy'}}, {at:230,dom:{...ready,state:'draft'}},
    {at:230,dom:null}, {at:230,dom:{...ready,idleReady:false}},
    {at:230,dom:{...ready,ok:false}},
    {at:230,dom:{...ready,url:'https://chatgpt.com/c/other'}},
    {at:230,dom:{...ready,composerActivityAt:99}},
  ]){
    const t=new TrafficTracker({staleMs:100,recoveryMs:60,maxProbeGapMs:45});
    t.started(request('lost'),0);
    t.observeIdle(3,ready,200);t.observeIdle(3,ready,220);
    assert.equal(t.observeIdle(3,interruption.dom,interruption.at),false);
    const resumed=Math.max(interruption.at,220)+20;
    assert.equal(t.observeIdle(3,ready,resumed),false);
    assert.equal(t.observeIdle(3,ready,resumed+20),false);
    assert.equal(t.snapshot(3,resumed+20).phase,'unknown');
  }
});
test('completion events and newer requests reset stale evidence; new requests stay busy',()=>{
  const t=new TrafficTracker({staleMs:100,recoveryMs:60,maxProbeGapMs:45});
  t.started(request('lost'),0);t.started(request('another-lost'),1);
  t.observeIdle(3,ready,200);t.observeIdle(3,ready,220);t.observeIdle(3,ready,240);
  t.started(request('fresh'),250);
  assert.deepEqual(t.snapshot(3,260),{phase:'running',activeRequests:3});
  assert.equal(t.observeIdle(3,ready,260),false);
  t.finished(request('fresh'),261);t.observeIdle(3,ready,280);
  t.finished(request('another-lost'),285);
  assert.equal(t.observeIdle(3,ready,300),false);
  assert.equal(t.observeIdle(3,ready,320),false);
  assert.equal(t.observeIdle(3,ready,340),false);
  assert.equal(t.observeIdle(3,ready,360),true);
});

test('recovery uses conservative bounds on sample time, not response latency',()=>{
  const t=new TrafficTracker({staleMs:100,recoveryMs:60,maxProbeGapMs:45,maxProbeAgeMs:5});
  t.started(request('lost'),0);
  assert.equal(t.observeIdle(3,ready,200,205),false);
  assert.equal(t.observeIdle(3,ready,220,225),false);
  assert.equal(t.observeIdle(3,ready,240,245),false);
  assert.equal(t.observeIdle(3,ready,260,265),false,'only 55ms of guaranteed evidence');
  assert.equal(t.observeIdle(3,ready,265,270),true);
});
test('late samples, invalid time ranges and gaps reset evidence rather than extending it',()=>{
  for(const [start,end] of [[230,236],[230,229],[260,265],[NaN,230]]){
    const t=new TrafficTracker({staleMs:100,recoveryMs:60,maxProbeGapMs:40,maxProbeAgeMs:5});
    t.started(request('lost'),0);
    t.observeIdle(3,ready,200,205);t.observeIdle(3,ready,220,225);
    assert.equal(t.observeIdle(3,ready,start,end),false);
    assert.equal(t.observeIdle(3,ready,280,280),false);
    assert.equal(t.snapshot(3,280).phase,'unknown');
  }
});
