import { resolve } from 'node:path';
import { branch } from './projection.mjs';

export const transcriptLines = 15;
const preamble = 'The following is a <SYSTEM_MESSAGE> not actually sent by the user. ' +
  'It is provided by the system as important information to pay attention to.';
const envelope = /<SYSTEM_MESSAGE>\s*\[Message\][^\r\n]*?\bsender=\S+/;
const operand = /"[^"\r\n]+"|'[^'\r\n]+'|[^\s\]"']+/y;
const untrusted = { kind: 'untrusted', lock: null };
const unquote = value => /^['"]/.test(value) ? value.slice(1, -1) : value;
// Match Python str.isspace() for protection fields and the lock terminator.
const lockSpace = /[\p{White_Space}\x1c-\x1f]/u;

function fold(value) {
  // Full folds can expand a single code point. Cherokee folds to uppercase.
  let result = '';
  for (const ch of value.normalize('NFD')) {
    if (ch === 'ı') result += ch;
    else if (ch === 'ẞ') result += 'ss';
    else if (/\p{Script=Cherokee}/u.test(ch)) result += ch.toUpperCase();
    else result += ch.toUpperCase().toLowerCase();
  }
  return result;
}

function patterns(value) {
  const values = value.split(',');
  if (values.length > 1024) return;
  const result = new Set();
  let budget = 65536;
  for (const raw of values) {
    if ([...raw].length > 4096) return;
    let start = 0, end = raw.length;
    while (start < end && lockSpace.test(raw[start])) start++;
    while (end > start && lockSpace.test(raw[end - 1])) end--;
    const pattern = raw.slice(start, end).replace(/\/+$/, '/**');
    const normalized = fold(pattern);
    budget -= Math.max([...pattern].length, [...normalized].length);
    if (budget < 0 || [...pattern].length > 4096 ||
        pattern.startsWith('~') || /[\\\0]/.test(pattern) || pattern.split('/').some(part =>
          !part || part === '.' || part === '..' || [...part].length > 255 || [...fold(part)].length > 512)) return;
    result.add(pattern.includes('[') ? pattern : normalized);
  }
  return [...result];
}

function unquotedProtectEnd(body, start) {
  let depth = 0;
  for (let pos = start; pos < body.length; pos++) {
    const ch = body[pos];
    if (lockSpace.test(ch) || ch === '"' || ch === "'") break;
    if (ch === '[') depth++;
    else if (ch === ']') {
      if (depth === 0) return pos;
      depth--;
    }
  }
  return -1;
}

function parseLock(body) {
  let pos = 0;
  function take(regex) {
    regex.lastIndex = pos;
    const token = regex.exec(body);
    if (token) pos = regex.lastIndex;
    return token;
  }
  function ref() {
    const raw = take(operand);
    if (!raw) return;
    const name = branch(unquote(raw[0]));
    return name?.replace(/^refs\/heads\//, '');
  }
  const role = take(/\[SUBAGENT_LOCK\s+role=(squad_lead|deputy)\s+branch=/y)?.[1];
  if (!role) return;
  const name = ref();
  if (!name?.startsWith('feat/')) return;
  let parent_branch = '', delegation_id = '', generation = 0;
  if (role === 'squad_lead') {
    if (/--dep-/i.test(name)) return;
  } else {
    if (!take(/\s+parent=/y)) return;
    parent_branch = ref();
    const binding = take(/\s+delegation=([^\s\]\0]+)\s+gen=([1-9]\d*)/y);
    if (!parent_branch || /--dep-/i.test(parent_branch) || !binding) return;
    const prefix = parent_branch + '--dep-';
    const deputy = name.slice(prefix.length);
    if (!name.startsWith(prefix) || /--dep-/i.test(deputy) || !/^[A-Za-z0-9][A-Za-z0-9_-]*$/.test(deputy)) return;
    delegation_id = binding[1];
    generation = Number(binding[2]);
    if (!Number.isSafeInteger(generation)) return;
  }
  if (!take(/\s+repo=/y)) return;
  const path = take(operand);
  if (!path) return;
  const repo = unquote(path[0]);
  if (!repo.startsWith('/') || repo.includes('\0') || resolve(repo) === '/') return;
  let protect = [];
  if (take(/\s+protect=/y)) {
    const quoted = take(/"[^"\r\n]+"|'[^'\r\n]+'/y);
    if (quoted) protect = patterns(unquote(quoted[0]));
    else {
      const start = pos;
      pos = unquotedProtectEnd(body, start);
      if (pos < 0) return;
      protect = patterns(body.slice(start, pos));
    }
    if (!protect) return;
  }
  if (!take(/\]/y)) return;
  if (pos < body.length && body[pos] !== '<' && !lockSpace.test(body[pos])) return;
  return { role, branch: name, repo, parent_branch, delegation_id, generation, protect };
}

function identity(row) {
  const user = row.type === 'USER_INPUT';
  if (!user && row.type !== 'SYSTEM_MESSAGE') return;
  if (typeof row.content !== 'string') return untrusted;
  const text = row.content.trimStart();
  const message = text.startsWith(preamble) ? text.slice(preamble.length).trimStart() : text;
  const match = envelope.exec(message);
  let body = text;
  if (match?.index === 0) {
    const content = /^[^\r\n]*?\bcontent=/.exec(message.slice(match[0].length));
    if (!content) return untrusted;
    body = message.slice(match[0].length + content[0].length).trimStart();
  }
  if (body.startsWith('[SUBAGENT_LOCK')) {
    const lock = parseLock(body);
    return lock ? { kind: 'locked', lock } : untrusted;
  }
  if (match?.index === 0) {
    return !user && body.trimEnd().replace(/<\/SYSTEM_MESSAGE>$/, '').trim()
      ? { kind: 'subagent', lock: null } : untrusted;
  }
  if (match || (message.startsWith('<SYSTEM_MESSAGE>') && message.includes('[Message]')) ||
      (!user && text.includes('[SUBAGENT_LOCK'))) return untrusted;
  if (user && text) return { kind: 'coordinator', lock: null };
}

export function authenticate(records) {
  let result = untrusted;
  let count = 0;
  for (const row of records) {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return untrusted;
    if (row.type === 'PLANNER_RESPONSE') break;
    const current = identity(row);
    if (current?.kind === 'locked' || current?.kind === 'untrusted') return current;
    if (current && result.kind !== 'subagent') result = current;
    if (++count === transcriptLines) break;
  }
  return result;
}

export function isLock(row) {
  return identity(row)?.kind === 'locked';
}

export function parseSubagentLock(text) {
  if (typeof text !== 'string') return null;
  const body = text.trimStart();
  if (!body.startsWith('[SUBAGENT_LOCK')) return null;
  return parseLock(body) ?? null;
}
