import {test} from 'node:test'
import assert from 'node:assert/strict'
import {arrangement, feedbackFor, pointAt, isLocalPage} from '../experiments/trial/trial.mjs'

const a = {id: 'a', round: 1, group: 'map'}
const b = {id: 'b', round: 1, group: 'map'}
const c = {id: 'c', round: 1, group: 'notes'}
const d = {id: 'd', round: 2, group: 'map'}

test('空轮没有预选稿；首次进入选择最新一轮的首份作品', () => {
  assert.equal(arrangement([]).current, undefined)
  assert.equal(arrangement([a, b, d]).current, d)
})

test('新稿不打断在用作品，同组保留独立版本，跨轮分开', () => {
  const view = arrangement([a, b, c, d], 'b')
  assert.equal(view.current, b)
  assert.deepEqual(view.rounds, [2, 1])
  assert.deepEqual([...view.groups.keys()], ['map', 'notes'])
  assert.deepEqual(view.variants, [a, b])
  assert.deepEqual(arrangement([a, b, c, d], 'd').variants, [d])
})

test('迟到的旧轮不能抢占新一轮；相似度重算允许拆分', () => {
  const items = [a, d, {...b, group: 'flow'}, c]
  assert.equal(arrangement(items).current, d)
  assert.equal(arrangement(items, 'b').variants.length, 1)
})

test('引用旧稿时使用当前轮次，单独回答追问时不夹带稿件或标注', () => {
  const state = {project: 'project', round: 3}
  const message = {type: 'feedback', ...state, text: '保留拖动'}
  const point = {x: .25, y: .8}
  assert.deepEqual(feedbackFor(state, ' 保留拖动 ', 'b', point), {...message, id: 'b', point})
  assert.deepEqual(feedbackFor(state, ' 保留拖动 ', null, point), message)
})

test('标注使用视窗比例，边缘点击约束在原型内', () => {
  const rect = {left: 20, top: 130, width: 400, height: 500}
  assert.deepEqual(pointAt(rect, {clientX: 120, clientY: 530}), {x: .25, y: .8})
  assert.deepEqual(pointAt(rect, {clientX: 19.9, clientY: 630.2}), {x: 0, y: 1})
})

test('拒绝跨站或非网页来源，只接受同源绝对路径', () => {
  const origin = 'http://127.0.0.1:8080'
  assert.equal(isLocalPage('/preview/one.html', origin), true)
  for (const path of ['//example.org', '/\\example.org', 'data:text/html,1', 'javascript:void(0)', 'file:///tmp/one', '', undefined]) {
    assert.equal(isLocalPage(path, origin), false)
  }
})
