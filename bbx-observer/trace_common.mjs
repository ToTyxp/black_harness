import { AGY_HEADER_CACHE_MAX_BYTES, DETAIL_TEXT_BUDGET_BYTES as limit,
  ROLLOUT_INDEX_MAX_BYTES } from './config.mjs';
import { CanonicalFact, QueryError, count, timestamp } from './projection.mjs';
import { ByteBudgetLru, decode } from './vault.mjs';

export const invalid = () => new QueryError('INVALID_DETAIL');
export const unavailable = () => new QueryError('TRACE_UNAVAILABLE');
export const stamp = value => timestamp(value) ?? null;
export const list = value => Array.isArray(value) ? value : [];
export const object = value => value && typeof value === 'object' && !Array.isArray(value);

// The reader owns these caches. A standalone query has no process-wide state.
export function createTraceCaches() {
  return { rollouts: new ByteBudgetLru(ROLLOUT_INDEX_MAX_BYTES),
    headers: new ByteBudgetLru(AGY_HEADER_CACHE_MAX_BYTES),
    transcripts: new ByteBudgetLru(ROLLOUT_INDEX_MAX_BYTES) };
}

export function tokens(data) {
  const result = {};
  for (const key of ['input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens', 'total_tokens']) {
    if (count(data?.[key]) != null) result[key] = data[key];
  }
  if (data && !Object.hasOwn(data, 'cached_input_tokens') && count(data.cache_read_tokens) != null) {
    result.cached_input_tokens = data.cache_read_tokens;
  }
  return result;
}

export function fact(kind, id, payload, ts, repo = null) {
  return CanonicalFact({ kind, fact_id: kind + ':' + id, source: kind.startsWith('agy_') ? 'agy' : 'rollout',
    repo, ts: stamp(ts), payload });
}

export function embedded(value) {
  if (typeof value !== 'string') return value;
  try {
    return decode(Buffer.from(value));
  } catch (error) {
    if (error.code !== 'INVALID_JSON') throw error;
    return null;
  }
}

const headLimit = 128 * 1024;
const elidedStep = Object.freeze({ kind: 'elided', summary: '中间记录已省略' });
const elidedBytes = Buffer.byteLength(JSON.stringify(elidedStep)) + 1;

export function detailBuffer() {
  const head = [], tail = [];
  let headBytes = 0, tailBytes = 0, inTail = false, elided = false, clipped = false;
  function add(step, { rawBytes = 0, wasClipped = false } = {}) {
    const bytes = Buffer.byteLength(JSON.stringify(step)) + 1;
    const effective = Math.max(bytes, rawBytes);
    if (!inTail && !elided && headBytes + bytes <= headLimit && headBytes + effective <= limit) {
      head.push({ step, bytes });
      headBytes += bytes;
      if (wasClipped) clipped = true;
      return true;
    }
    inTail = true;
    if (!elided && headBytes + tailBytes + effective <= limit) {
      tail.push({ step, bytes });
      tailBytes += bytes;
      if (wasClipped) clipped = true;
      return true;
    }
    elided = true;
    const maxTail = limit - headBytes - elidedBytes;
    if (effective > maxTail || bytes > maxTail) return false;
    while (tail.length && tailBytes + bytes > maxTail) {
      tailBytes -= tail.shift().bytes;
    }
    if (tailBytes + bytes > maxTail) return false;
    tail.push({ step, bytes });
    tailBytes += bytes;
    if (wasClipped) clipped = true;
    return true;
  }
  function finish() {
    const steps = elided ? [...head.map(e => e.step), elidedStep, ...tail.map(e => e.step)]
      : [...head.map(e => e.step), ...tail.map(e => e.step)];
    return { steps, truncated: elided || clipped };
  }
  return { add, finish };
}
