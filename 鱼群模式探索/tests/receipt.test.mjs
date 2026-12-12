import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync} from 'node:fs';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {readReceipt,publishReceipt,waitReceipt} from '../experiments/receipt.mjs';

test('读取和等待只依赖交付回执，不连接后台进程',async()=>{
  const dir=mkdtempSync(join(tmpdir(),'receipt-'));
  const first={status:'running',cursor:1,round:1,items:[{round:1,tag:'1-1'}],failures:[]};
  publishReceipt(dir,first);
  const waiting=waitReceipt(dir,1);
  publishReceipt(dir,{...first,round:2,cursor:2,items:[...first.items,{round:2,tag:'2-1'}]});
  assert.equal((await waiting).items[0].tag,'2-1');
  assert.equal((await waitReceipt(dir,1)).cursor,2);
  assert.equal(readReceipt(dir,1).items[0].tag,'1-1');
  assert.throws(()=>readReceipt(dir,4));
  await assert.rejects(waitReceipt(dir,5));
  publishReceipt(dir,{...first,status:'stopped'});
  assert.equal((await waitReceipt(dir,1)).status,'stopped');
});
