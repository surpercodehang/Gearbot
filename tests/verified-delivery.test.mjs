import test from 'node:test';
import assert from 'node:assert/strict';
import {selectCadVersions,selectVerifiedVersions} from '../src/deliverables.mjs';

test('another review in the same turn preserves a verified model named in the final reply',()=>{
  const release={model:'M/shaft.masta',request:'布置模型',review:{},reviewKey:'assemblyReview'};
  const turn={request:release.request,pendingMasta:[release],assemblyReview:{}};
  const named=selectVerifiedVersions(turn,new Set(['m/shaft.masta']));
  assert.deepEqual(named.verified,[release]);assert.deepEqual(named.selected,[release]);assert.equal(named.fallback,undefined);
  const unnamed=selectVerifiedVersions(turn,new Set());
  assert.deepEqual(unnamed.selected,[release]);assert.equal(unnamed.fallback,release);
});
test('a later verified build wins while steering to a different requirement invalidates the old delivery',()=>{
  const earlier={model:'a.masta',request:'原范围',review:{},reviewKey:'assemblyReview'};
  const current={...earlier,model:'b.masta',review:{}};
  const turn={request:current.request,pendingMasta:[earlier,current],assemblyReview:current.review};
  assert.deepEqual(selectVerifiedVersions(turn,new Set()).selected,[current]);
  assert.deepEqual(selectVerifiedVersions(turn,new Set(['a.masta'])).selected,[earlier]);
  turn.request+='并补建斜孔';
  assert.deepEqual(selectVerifiedVersions(turn,new Set(['a.masta'])).verified,[]);
  assert.deepEqual(selectVerifiedVersions(turn,new Set()).selected,[]);
});

test('CAD retries prefer verified drawing dimensions within each requested scope',()=>{
  const attempt=(id,state,markedDesign,parameterCount,page)=>({args:{mode:'both',page},
    result:{sha256:'source',files:[id],state,parameterCount,coverageStats:{markedDesign}}});
  const first=attempt('first.dwg','verified',12,85);
  const better=attempt('better.dwg','verified',24,82);
  const failed=attempt('failed.dwg','partial',0,0);
  const detail=attempt('detail.dwg','verified',4,8,1);
  const universal=attempt('universal.dwg','partial',3,7);
  universal.args.genericOnly=true;
  const defaultRetry={...better,args:{...better.args,genericOnly:false}};
  assert.deepEqual(selectCadVersions([first,better,failed,detail],new Set(['first.dwg','failed.dwg'])),[better,detail]);
  assert.deepEqual(selectCadVersions([first,universal,defaultRetry],new Set()),[defaultRetry,universal]);
  assert.deepEqual(selectCadVersions([failed],new Set()),[failed]);
});
