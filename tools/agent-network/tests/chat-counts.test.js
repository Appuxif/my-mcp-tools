const {test}=require('node:test');
const assert=require('node:assert/strict');
const {baseline,observe,summary}=require('../extension/chat-counts.js');
const m=(id,role,turn=null)=>({id,role,turn});
const snap=(...entries)=>({ready:!!entries.length,entries});
const initial=snap(m('u0','user',10),m('a0','assistant',11));

test('baseline excludes history; new IDs count separately by role, not rerenders or text',()=>{
  const b=baseline(initial,false,100);
  assert.deepEqual(summary(b),{user:0,assistant:0,total:0,startedAt:100,late:false});
  const updated=snap(...initial.entries,m('u1','user',12),m('a1','assistant',13),m('a1','assistant',13),m('tool','tool',14));
  const a=observe(b,updated);
  assert.deepEqual(summary(a),{user:1,assistant:1,total:2,startedAt:100,late:false});
  assert.equal(observe(a,updated),a);
  assert.equal(observe(a,snap()),a);
});
test('regeneration with a new ID on a session turn counts once; old lazy history does not',()=>{
  const b=baseline(initial);
  const a=observe(b,snap(m('older-u','user',2),m('older-a','assistant',3),...initial.entries,m('u1','user',12),m('a1','assistant',13)));
  assert.equal(summary(a).total,2);
  const regenerated=observe(a,snap(m('u1','user',12),m('a2','assistant',13)));
  assert.equal(summary(regenerated).assistant,2);
  assert.equal(observe(regenerated,snap(m('u1','user',12),m('a1','assistant',13))),regenerated);
});
test('unknown turn indices use observed ordered anchors and never count newly visible history before baseline',()=>{
  const b=baseline(snap(m('u0','user'),m('a0','assistant')));
  const a=observe(b,snap(m('older','user'),m('u0','user'),m('a0','assistant'),m('u1','user'),m('a1','assistant')));
  assert.equal(summary(a).total,2);
  const later=observe(a,snap(m('u1','user'),m('a1','assistant'),m('u2','user')));
  assert.equal(summary(later).total,3);
  assert.equal(observe(later,snap(m('unknown','user'))),later);
});
test('missing baseline waits for ready metadata, marks late initialization',()=>{
  assert.equal(baseline(snap()),null);
  assert.equal(observe(null,snap()),null);
  assert.deepEqual(summary(observe(null,initial,100)),{user:0,assistant:0,total:0,startedAt:100,late:true});
});

const virtual=(atTail,...entries)=>({source:'virtualized',atTail,ready:!!entries.length,entries});
test('virtualized baseline waits for transcript tail; scrollback never contributes to counts',()=>{
  assert.equal(baseline(virtual(false,m('old','user'))),null);
  assert.equal(observe(null,virtual(false,m('old','user'))),null);
  const b=observe(null,virtual(true,m('u0','user'),m('a0','assistant')),100);
  assert.equal(summary(b).total,0);
  const a=observe(b,virtual(true,m('u0','user'),m('a0','assistant'),m('u1','user'),m('a1','assistant')));
  assert.equal(summary(a).total,2);
  assert.equal(observe(a,virtual(false,m('old','user'),m('u0','user'),m('a0','assistant'))),a);
  const shifted=observe(a,virtual(true,m('u1','user'),m('a1','assistant'),m('u2','user'),m('a2','assistant')));
  assert.equal(summary(shifted).total,4);
  const gap=observe(shifted,virtual(true,m('unrelated','user'),m('unrelated-a','assistant')));
  assert.equal(summary(gap).total,4);
  assert.equal(summary(gap).gap,true);
  const resumed=observe(gap,virtual(true,m('unrelated','user'),m('unrelated-a','assistant'),m('u3','user'),m('a3','assistant')));
  assert.equal(summary(resumed).total,6);
  assert.equal(summary(resumed).gap,true);
  assert.equal(observe(resumed,virtual(true,m('unrelated','user'),m('unrelated-a','assistant'),m('u3','user'),m('a3','assistant'))),resumed);
  assert.equal(observe(shifted,virtual(true,m('u1','user'),m('a1','assistant'),m('u2','user'),m('a2','assistant'))),shifted);
});
