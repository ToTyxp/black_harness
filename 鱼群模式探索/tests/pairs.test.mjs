import test from 'node:test';
import assert from 'node:assert/strict';
import {comparePairs} from '../benchmarks/pairs.mjs';

test('每四稿六对，误合和漏合按对独立计算',()=>{
  assert.deepEqual(comparePairs([[[0,2,3]]],[[[0,1,2]]]),{same:1,wrongMerge:2,missed:2,different:1});
  assert.throws(()=>comparePairs([],[[[1,2]]]));
});
