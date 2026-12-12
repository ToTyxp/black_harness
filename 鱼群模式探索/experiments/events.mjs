import { appendFileSync, readFileSync, existsSync } from 'node:fs';

function immutable(value) {
  if (value && typeof value === 'object') {
    for (const part of Object.values(value)) immutable(part);
    Object.freeze(value);
  }
  return value;
}

export function readEvents(file) {
  if (!existsSync(file)) return [];
  const raw = readFileSync(file, 'utf8');
  if (raw && !raw.endsWith('\n')) throw new Error('事件账本末行不完整，停止追加');
  return raw.split('\n').slice(0, -1).map((line, i) => {
    const event = JSON.parse(line);
    if (event.seq !== i + 1) throw new Error('事件序号不连续');
    return immutable(event);
  });
}

// Single writer. A listener publishing another event cannot overtake its siblings.
export function createBus(file) {
  const listeners = new Set(), queue = [];
  let seq = readEvents(file).length;
  let dispatching = false;
  function subscribe(type, notify) {
    const listener = { type, notify };
    listeners.add(listener);
    return () => listeners.delete(listener);
  }
  function publish(type, { project, round, by }, data = {}) {
    if (!type || !project || !by || !Number.isInteger(round) || round < 1)
      throw new TypeError('缺少事件来源、项目或轮次');
    const line = JSON.stringify({ seq:seq+1, at:Date.now(), type, project, round, by, data });
    appendFileSync(file, line + '\n', {mode:0o600});
    seq++;
    const event = immutable(JSON.parse(line));
    queue.push(event);
    if (dispatching) return event;
    dispatching = true;
    const errors = [];
    try {
      while (queue.length) {
        const next = queue.shift();
        for (const {type, notify} of [...listeners]) {
          if (type !== '*' && type !== next.type) continue;
          try { notify(next); } catch (err) { errors.push(err); }
        }
      }
    } finally { dispatching = false; }
    if (errors.length) throw new AggregateError(errors, '广播订阅者出错');
    return event;
  }
  return { publish, subscribe };
}

export function emptyState(examples = []) {
  return { project:null, idea:'', round:0, status:'idle', question:'', message:'', items:[], examples };
}

export function isCurrent(state, event) {
  return state.project === event.project && state.round === event.round;
}

// Projection consumes only recorded facts, never calls a model or restarts work.
export function projectState(state, event) {
  const { type, project, round, data } = event;
  if (type === 'idea.published') {
    return { ...emptyState(state.examples), project, round, idea:data.text, status:'running' };
  }
  if (type === 'intent.updated' && project === state.project && round === state.round + 1) {
    return { ...state, round, status:'running', question:'', message:'' };
  }
  if (!isCurrent(state,event) || state.status !== 'running') return state;
  switch (type) {
    case 'question.asked': return { ...state, question:data.text };
    case 'question.failed': return { ...state, message:'这轮没能提出追问，你可以直接补充想法。' };
    case 'grouping.failed': return { ...state, message:state.message+' 这轮未完成相似性判断，全部可用版本都已保留。' };
    case 'prototype.ready': return { ...state, items:[...state.items, data.item] };
    case 'prototypes.grouped': {
      const items = state.items.map(item => item.round === round && data.groups[item.id]
        ? {...item, group:data.groups[item.id]} : item);
      return { ...state, items };
    }
    case 'round.completed': return { ...state, status:'done', message:data.message || state.message };
    case 'exploration.stopped': return { ...state, status:'stopped', message:data.message };
    default: return state;
  }
}
