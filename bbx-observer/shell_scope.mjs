import { resolve } from 'node:path';
import { localPath } from './projection.mjs';
import { directoryHasEscapingSymlink, verifyRecursiveDirectoryScope } from './vault.mjs';

export const safePseudoDevices = new Set(['/dev/null', '/dev/stdout', '/dev/stderr', '/dev/stdin']);
export const rawBbx = line => /(?:^|[^A-Za-z0-9_.-])(?:bbx|bbx\.py|bbx_cli(?:\.py)?)(?:$|[^A-Za-z0-9_.-])|assembly[/.]bbx_cli|bbx[-_]runtime/i.test(line);

// Preserve every .. component until the physical path walker has seen it.
export function joinRawPosix(base, rel) {
  if (typeof rel !== 'string' || !rel || /[\x00-\x1f\x7f]/.test(rel)) return null;
  if (rel.startsWith('/')) return rel.replace(/\/+/g, '/');
  if (typeof base !== 'string' || !base.startsWith('/') || /[\x00-\x1f\x7f]/.test(base)) return null;
  const cleanBase = base === '/' ? '' : base.replace(/\/+$/g, '');
  return `${cleanBase}/${rel}`.replace(/\/+/g, '/');
}

const shellTokenRe = /(?<![^\s;&|()\n])#[^\n]*|(&>>?|\d*(?:<<<|<<-?|<>|>>|>\||[<>]&|[<>]))|(&&|\|\||[;&|()\n])|((?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|`[^`]*`|\\[\s\S]|[^\s;|&<>()'"`\\])+)|([^\t ]|\r)/y;
const shellWordPartRe = /'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]|[^'"\\]/g;
const activeDoubleQuoteRe = /(?:^|[^\\])(?:\\\\)*[$`!]/;

export function decodeShellWord(raw, { delimiter = false } = {}) {
  let value = '', literal = true, firstGlob = -1, consumed = 0;
  for (const [piece] of raw.matchAll(shellWordPartRe)) {
    consumed += piece.length;
    if (piece.startsWith("'")) value += piece.slice(1, -1);
    else if (piece.startsWith('"')) {
      const inner = piece.slice(1, -1);
      if (activeDoubleQuoteRe.test(inner)) literal = false;
      value += inner.replace(/\\(["\\$`\n])/g, (_, ch) => ch === '\n' ? '' : ch);
    } else if (piece.startsWith('\\')) {
      if (piece !== '\\\n') value += piece.slice(1);
    } else {
      if (/[$`!{}]/.test(piece)) literal = false;
      if (firstGlob < 0 && /[*?[\]{}]/.test(piece)) firstGlob = value.length;
      value += piece;
    }
  }
  if (delimiter) return { value, literal: true, hasGlob: false, globDir: null, multiLevelGlob: false };
  if (consumed !== raw.length || /^~(?!\/|$)|^=/.test(raw)) literal = false;
  const hasGlob = firstGlob >= 0;
  const suffix = hasGlob ? value.slice(firstGlob) : '';
  const multiLevelGlob = suffix.includes('/') || suffix.includes('**');
  const slash = value.slice(0, firstGlob).lastIndexOf('/');
  const globDir = !hasGlob ? null : slash < 0 ? '.' : slash === 0 ? '/' : value.slice(0, slash);
  return { value, literal, hasGlob, globDir, multiLevelGlob };
}

// Keep the token shape shared with the single-argv BBX CLI recognizer. Unsupported
// operators remain visible even when they occur before the first command.
export function splitShellCommands(source) {
  const commands = [];
  let tokens = [], pending = '', valid = true, cursor = 0, openParens = 0, lineHeredocs = [];
  const flush = separator => {
    const closeParens = Number(separator === ')');
    if (!tokens.length && separator && separator !== '\n') valid = false;
    let cmd = null;
    if (tokens.length || pending || openParens || closeParens || !valid) {
      cmd = { tokens, separator, openParens, closeParens, syntaxOk: valid && !pending, heredocBodies: [] };
      commands.push(cmd);
    }
    for (const hd of lineHeredocs) hd.command ??= cmd;
    tokens = []; pending = ''; valid = true; openParens = 0;
    if (separator === '\n' && lineHeredocs.length) {
      while (cursor < source.length && lineHeredocs.length) {
        const nl = source.indexOf('\n', cursor);
        const rawLine = nl < 0 ? source.slice(cursor) : source.slice(cursor, nl);
        cursor = nl < 0 ? source.length : nl + 1;
        const hd = lineHeredocs[0];
        if ((hd.stripTabs ? rawLine.replace(/^\t+/, '') : rawLine) === hd.delimiter) { lineHeredocs.shift(); continue; }
        hd.command?.heredocBodies.push(rawLine);
      }
      if (lineHeredocs.length) { for (const hd of lineHeredocs) if (hd.command) hd.command.syntaxOk = false; lineHeredocs = []; }
    }
  };
  while (cursor < source.length) {
    if (source[cursor] === ' ' || source[cursor] === '\t') { cursor++; continue; }
    shellTokenRe.lastIndex = cursor;
    const match = shellTokenRe.exec(source);
    if (!match) { valid = false; break; }
    cursor = shellTokenRe.lastIndex;
    const [, redirect, separator, word, other] = match;
    if (other !== undefined) valid = false;
    else if (redirect !== undefined) {
      if (pending || !['<', '>', '>>'].includes(redirect)) valid = false;
      pending = redirect;
    } else if (word !== undefined) {
      if (word === '\\\n') continue;
      const isHeredoc = /^\d*<<-?$/.test(pending);
      if (isHeredoc) lineHeredocs.push({ command: null, delimiter: decodeShellWord(word, { delimiter: true }).value, stripTabs: pending.includes('-') });
      tokens.push({ raw: word, redirect: pending, isHeredoc });
      pending = '';
    } else if (separator !== undefined) {
      if (separator === '(' && !tokens.length && !pending) openParens++;
      else flush(separator);
    }
  }
  flush('');
  if (lineHeredocs.length && commands.length) commands.at(-1).syntaxOk = false;
  if (commands.at(-1)?.separator === '&&') commands.at(-1).syntaxOk = false;
  return commands;
}

const plain = word => Boolean(word?.literal && !word.hasGlob);
const pathWord = word => plain(word) && Boolean(word.value) && !/[\x00-\x1f\x7f]/.test(word.value);
const pathValue = word => /^~(?:\/|$)/.test(word.value) && !word.raw.startsWith('~') ? `./${word.value}` : word.value;
const readFlags = {
  cat: 'nbAeEstTuv', head: 'qv', tail: 'qv', ls: 'aAlh1FrtR', wc: 'lwcmL',
  grep: 'nivlcHhqEFwxosrR', rg: 'nivlcHqFwSs',
};

function inspectRead(name, args, seg, hasStdin = false) {
  const search = name === 'grep' || name === 'rg';
  const count = name === 'head' || name === 'tail';
  const operands = [];
  let recursive = name === 'rg', files = false, pattern = false, end = false, badOperand = false;
  for (let i = 0; i < args.length; i++) {
    const word = args[i], v = word.value;
    if (!end && v === '--') { end = true; word.consumed = true; continue; }
    if (end || v === '-' || !v.startsWith('-')) {
      if (!word.literal || word.multiLevelGlob) badOperand = true;
      operands.push(word);
      continue;
    }
    if (!plain(word) || operands.length) return false;
    if (name === 'rg' && v === '--line-number') { word.consumed = true; continue; }
    if (name === 'rg' && v === '--files') { files = true; word.consumed = true; continue; }
    if (v.startsWith('--')) return false;
    const consumedWords = [word];
    for (let j = 1; j < v.length; j++) {
      const flag = v[j];
      if (readFlags[name].includes(flag)) {
        if ((name === 'ls' && flag === 'R') || (name === 'grep' && /[rR]/.test(flag))) recursive = true;
        continue;
      }
      if (!(count && 'nc'.includes(flag)) && !(search && 'CABe'.includes(flag))) return false;
      const attached = v.slice(j + 1);
      if (!attached && !plain(args[++i])) return false;
      if (!attached) consumedWords.push(args[i]);
      const value = attached || args[i].value;
      if (flag === 'e') pattern = true;
      else if (!(count ? /^[+-]?\d+$/ : /^\d+$/).test(value)) return false;
      break;
    }
    for (const cw of consumedWords) cw.consumed = true;
  }
  if (files && pattern) return false;
  if (search && !files && !pattern) {
    const pat = operands.shift();
    if (!plain(pat)) return false;
    pat.consumed = true;
  }
  if (badOperand) return false;
  if (!operands.length && ((name === 'grep' && recursive) || (name === 'rg' && (!hasStdin || files)) || name === 'ls')) {
    (recursive ? seg.recursiveReadOps : seg.readOps).push('.');
  }
  for (const word of operands) {
    if (word.hasGlob) {
      // A search pattern or recursive target cannot be inferred from shell expansion.
      if (search || recursive || !word.globDir || word.multiLevelGlob) return false;
      if (name !== 'cat' && !end && word.globDir === '.' && !word.value.includes('/')) return false;
      const dir = word.globDir;
      seg.globDirs.push(/^~(?:\/|$)/.test(dir) && !word.raw.startsWith('~') ? `./${dir}` : dir);
    } else {
      if (!pathWord(word)) return false;
      (recursive ? seg.recursiveReadOps : seg.readOps).push(pathValue(word));
    }
  }
  return true;
}

// Each expression describes complete, read-only options for one subcommand.
const gitFlags = {
  status: /^(?:-[sbuz]+|--(?:short|branch|porcelain(?:=v[12])?|show-stash|no-ahead-behind|null))$/,
  log: /^(?:-\d+|-n\d+|-[pU]|--(?:oneline|stat|name-only|name-status|no-patch|graph|all|decorate|no-decorate|reverse|max-count=\d+))$/,
  show: /^(?:-[sp]|--(?:stat|name-only|name-status|no-patch|oneline|summary|pretty=oneline))$/,
  diff: /^(?:-[psw]|--(?:cached|staged|stat|shortstat|numstat|name-only|name-status|check|summary|quiet|exit-code|no-ext-diff|no-textconv))$/,
  branch: /^(?:-[arlv]+|--(?:list|all|remotes|verbose|show-current|merged|no-merged|contains))$/,
  'rev-parse': /^--(?:short(?:=\d+)?|verify|quiet|abbrev-ref|show-toplevel|show-prefix|git-dir|git-common-dir|is-inside-work-tree)$/,
  'ls-files': /^(?:-[csdomutz]+|--(?:cached|stage|others|deleted|modified|unmerged|exclude-standard|full-name))$/,
  'ls-tree': /^(?:-[rdtlz]+|--(?:name-only|name-status|full-tree|full-name))$/,
  'cat-file': /^-[pets]$/,
  'merge-base': /^(?:-a|--(?:all|is-ancestor|octopus|independent|fork-point))$/,
  describe: /^--(?:tags|always|all|long|exact-match|abbrev=\d+)$/,
};

function inspectGit(args, seg) {
  let i = 0;
  while (i < args.length) {
    const word = args[i];
    if (!plain(word)) return false;
    if (word.value === '-P' || word.value === '--no-pager') {
      word.consumed = true;
      i++;
      continue;
    }
    if (word.value !== '-C') break;
    const dir = args[i + 1];
    if (!pathWord(dir) || dir.value.startsWith('-')) return false;
    seg.gitDirs.push({ flag: '-C', path: pathValue(dir) });
    // Each -C operand belongs to the preceding Git directory, not the final one.
    word.consumed = true;
    dir.consumed = true;
    i += 2;
  }
  const verb = args[i++]?.value;
  if (!Object.hasOwn(gitFlags, verb)) return false;
  let end = false, listBranches = false, recursive = false;
  const operands = [];
  for (; i < args.length; i++) {
    const word = args[i], v = word.value;
    if (!pathWord(word) || /^--(?:no-index|ext-diff|textconv)(?:=|$)/.test(v)) return false;
    if (!end && v === '--') { end = true; continue; }
    if (!end && v.startsWith('-')) {
      if (!gitFlags[verb].test(v)) return false;
      if (verb === 'branch' && (v === '--list' || /^-[arlv]*l[arlv]*$/.test(v))) listBranches = true;
      if (verb === 'ls-files' && (v === '--others' || /^-[csdomutz]*o[csdomutz]*$/.test(v))) recursive = true;
      continue;
    }
    if (verb === 'branch' && !listBranches) return false;
    if (v.startsWith(':') || /[*?[\]]/.test(v)) return false;
    operands.push(pathValue(word));
  }
  const bucket = recursive ? seg.recursiveReadOps : seg.readOps;
  for (const operand of operands) bucket.push(operand);
  if (recursive && !operands.length) seg.recursiveReadOps.push('.');
  return true;
}

function inspectCommand(words, seg, hasStdin = false) {
  const [exec, ...args] = words;
  if (!exec || (!plain(exec) && exec.raw !== '[')) return false;
  const name = exec.value;
  if (name === 'true' || name === 'pwd') { if (!args.length) { seg.alwaysOk = true; return true; } return false; }
  if (name === 'false') { if (!args.length) { seg.isFalse = true; return true; } return false; }
  if (name === 'echo') { if (args.every(plain)) { seg.alwaysOk = true; return true; } return false; }
  if (name === 'cd') {
    if (args.length === 2 && plain(args[0]) && ['-L', '-P'].includes(args[0].value)) {
      seg.cdPhysical = args.shift().value === '-P';
    }
    if (args.length !== 1 || !pathWord(args[0]) || args[0].value.startsWith('-')) return false;
    seg.cdTarget = pathValue(args[0]);
    return true;
  }
  if (name === 'test' || name === '[') {
    if (name === '[' && args.pop()?.value !== ']') return false;
    if (args.length !== 2 || !plain(args[0]) || !/^-[efdrwxsLh]$/.test(args[0].value) || !pathWord(args[1])) return false;
    seg.readOps.push(pathValue(args[1]));
    return true;
  }
  if (name === 'git') return inspectGit(args, seg);
  return Object.hasOwn(readFlags, name) && inspectRead(name, args, seg, hasStdin);
}

const bbxEntry = /(?:^|\/)(?:bbx(?:\.py)?|bbx_cli(?:\.py)?)$/i;
function directBbx(words) {
  const program = words[0]?.value ?? '';
  if (bbxEntry.test(program)) return true;
  if (!/(?:^|\/)python(?:\d+(?:\.\d+)*)?$/i.test(program)) return false;
  let i = 1;
  while (/^-[BEISs]+$/.test(words[i]?.value ?? '')) i++;
  if (words[i]?.value === '--') i++;
  return bbxEntry.test(words[i]?.value ?? '');
}

export function inspectShellSegments(line) {
  const commands = splitShellCommands(line), segments = [];
  let hasBbx = false, unverified = !commands.length, prevPipe = false;
  for (const cmd of commands) {
    const hasPipeIn = prevPipe;
    prevPipe = cmd.separator === '|';
    const seg = {
      separator: cmd.separator, openParens: cmd.openParens, closeParens: cmd.closeParens,
      pipeIsolated: cmd.separator === '|' || (hasPipeIn && !cmd.openParens),
      readOps: [], recursiveReadOps: [], globDirs: [], gitDirs: [],
      shellOps: { readOps: [], writeOps: [] },
    };
    const words = [], all = [];
    let valid = cmd.syntaxOk && !cmd.openParens && !cmd.closeParens &&
      !cmd.heredocBodies?.length && ['', '&&', ';', '\n'].includes(cmd.separator);
    let hasStdinRedirect = false;
    for (const token of cmd.tokens) {
      const word = { raw: token.raw, ...decodeShellWord(token.raw) };
      all.push(word);
      if (!token.redirect) { words.push(word); continue; }
      if (token.redirect.includes('<')) hasStdinRedirect = true;
      if (!pathWord(word) || !['<', '>', '>>'].includes(token.redirect)) { valid = false; continue; }
      const bucket = token.redirect === '<' ? seg.shellOps.readOps : seg.shellOps.writeOps;
      bucket.push(pathValue(word));
    }
    const direct = directBbx(words);
    const program = words[0]?.value ?? '';
    const recognized = direct || inspectCommand(words, seg, hasPipeIn || hasStdinRedirect);
    if (direct || /bbx[-_]runtime/i.test(program)) hasBbx = true;
    else if (!recognized && program !== 'git') {
      const joined = words.map(w => w.value).join(' ');
      if (rawBbx(joined) || rawBbx(joined.replace(/\\\n|['"\\]/g, ''))) hasBbx = true;
    }
    if (direct && (commands.length !== 1 || cmd.separator || words.length !== all.length || !words.every(plain))) valid = false;
    if (!valid || !recognized) {
      unverified = true;
      if (!recognized) {
        seg.readOps = []; seg.recursiveReadOps = []; seg.globDirs = []; seg.gitDirs = [];
        seg.cdTarget = undefined; seg.alwaysOk = false; seg.isFalse = false;
      }
    }
    // Literal BBX argv is validated by cliTool against its own command contract.
    if (!direct || !valid) segments.push(seg);
  }
  return { hasBbx, unverified, segments };
}

function resolveOperand(value, base, homeRoot) {
  if (typeof value !== 'string' || !value || /[\x00-\x1f\x7f]/.test(value)) return null;
  if (value.startsWith('file://')) {
    const match = /^file:\/\/(?:localhost)?(\/[^?#]*)$/.exec(value);
    if (!match) return null;
    try { value = decodeURIComponent(match[1]); }
    catch { return null; }
  } else if (value === '~' || value.startsWith('~/')) {
    if (typeof homeRoot !== 'string' || !homeRoot.startsWith('/')) return null;
    value = homeRoot + value.slice(1);
  }
  const path = joinRawPosix(base, value);
  return path && localPath(resolve(path)) ? path : null;
}

export async function evaluateShellCalls({
  shellCalls, defaultBaseCwd, homeRoot, verifyTargetPath, ownsTarget, pathMemo = new Map(), recursiveCachePrefix,
}) {
  let unverified = false, conflict = false;
  const apply = result => {
    if (result.conflict) conflict = true;
    if (result.unverified || (!result.ok && !result.conflict)) unverified = true;
    return result.ok;
  };
  const ownsRead = target => ownsTarget(target, true);
  const ownsWrite = target => ownsTarget(target, false);
  const check = async (value, base, kind) => {
    if (safePseudoDevices.has(value) && (kind === 'read' || kind === 'write')) return;
    const path = resolveOperand(value, base, homeRoot);
    if (!path) { unverified = true; return; }
    if (kind === 'recursive') {
      const cachePrefix = typeof recursiveCachePrefix === 'function' ? recursiveCachePrefix(path) : recursiveCachePrefix;
      apply(await verifyRecursiveDirectoryScope(path, ownsRead, ownsWrite, pathMemo, { cachePrefix }));
      return;
    }
    const checked = await verifyTargetPath(path, kind !== 'write');
    if (apply(checked) && kind === 'glob' &&
        await directoryHasEscapingSymlink(checked.physicalPath, ownsRead, pathMemo)) conflict = true;
  };
  const advance = async (value, base, { physical = false, git = false }) => {
    const path = resolveOperand(value, base, homeRoot);
    if (!path || safePseudoDevices.has(path)) {
      unverified = true;
      return { ok: false, next: null, missing: false, isDirectory: false, traversedMissing: false, invalidTrailingSlash: false };
    }
    const checked = await verifyTargetPath(path, false), ok = apply(checked);
    const meta = {
      missing: Boolean(checked.missing), isDirectory: Boolean(checked.isDirectory),
      traversedMissing: Boolean(checked.traversedMissing), invalidTrailingSlash: Boolean(checked.invalidTrailingSlash),
    };
    if (!git && /(?:^|\/)\.\.(?:\/|$)/.test(value)) {
      const logical = await verifyTargetPath(resolve(path), false);
      if (!apply(logical) || !ok) return { ok: false, next: null, ...meta };
      if (logical.physicalPath !== checked.physicalPath) { unverified = true; return { ok: false, next: null, ...meta }; }
    }
    if (!ok) return { ok: false, next: null, ...meta };
    return { ok: true, next: git || physical ? checked.physicalPath : resolve(path), ...meta };
  };
  for (const call of shellCalls) {
    if (call.unverified || call.explicitCwdUnverified) unverified = true;
    const initialCwd = call.explicitCwd ?? defaultBaseCwd ?? null;
    if (!initialCwd) unverified = true;
    else apply(await verifyTargetPath(initialCwd, false));
    const maxCwds = 16;
    let cwds = new Set([initialCwd]), fallthrough = new Set(), orTrue = new Set(), shortCircuited = false, fallthroughOverflow = false;
    const cap = (set, { deferOverflow = false } = {}) => {
      if (set.size <= maxCwds) return set;
      if (deferOverflow) fallthroughOverflow = true;
      else unverified = true;
      const kept = initialCwd && set.has(initialCwd)
        ? [initialCwd, ...[...set].filter(c => c !== initialCwd).slice(0, maxCwds - 1)] : [...set].slice(0, maxCwds);
      return new Set(kept);
    };
    const addAll = (target, src, opts) => { for (const v of src) target.add(v); return cap(target, opts); };
    const cwdStack = [];
    for (const seg of call.segments ?? []) {
      for (let k = 0; k < (seg.openParens ?? 0); k++) {
        cwdStack.push({ cwds: new Set(cwds), fallthrough: new Set(fallthrough), orTrue: new Set(orTrue), shortCircuited, fallthroughOverflow });
        fallthrough = new Set(); orTrue = new Set(); shortCircuited = false; fallthroughOverflow = false;
      }
      let okCwds = new Set(), failCwds = new Set();
      if (!shortCircuited) {
        for (const c of cwds) {
          if (c === null) unverified = true;
          let redirFail = false, redirUncertain = false;
          const checkRedir = async (value, isWrite) => {
            if (safePseudoDevices.has(value)) return;
            const path = resolveOperand(value, c, homeRoot);
            if (!path) { unverified = true; redirUncertain = true; return; }
            const checked = await verifyTargetPath(path, !isWrite);
            if (!apply(checked)) { redirUncertain = true; return; }
            if (checked.invalidTrailingSlash || checked.traversedMissing ||
                (isWrite ? (!checked.missing && checked.isDirectory) : checked.missing)) { unverified = true; redirFail = true; }
            else if (isWrite ? checked.missing : checked.isDirectory) { unverified = true; redirUncertain = true; }
          };
          for (const path of seg.shellOps.readOps) await checkRedir(path, false);
          for (const path of seg.shellOps.writeOps) await checkRedir(path, true);
          let base = c;
          for (const dir of seg.gitDirs) {
            const g = await advance(dir.path, base, { git: true });
            if ((g.ok && !g.missing && g.isDirectory === false) || g.traversedMissing || g.invalidTrailingSlash) unverified = true;
            base = g.next;
          }
          for (const path of seg.readOps) await check(path, base, 'read');
          for (const path of seg.recursiveReadOps) await check(path, base, 'recursive');
          for (const path of seg.globDirs) await check(path, base, 'glob');
          if (seg.cdTarget === undefined) {
            const hasRedir = seg.shellOps.readOps.length > 0 || seg.shellOps.writeOps.length > 0;
            if (!redirFail && !seg.isFalse) okCwds.add(c);
            if (redirFail || redirUncertain || hasRedir || !seg.alwaysOk) failCwds.add(c);
          } else {
            const res = await advance(seg.cdTarget, c, { physical: seg.cdPhysical });
            failCwds.add(c);
            if (redirFail || !res.ok || (!res.missing && !res.isDirectory) ||
                res.invalidTrailingSlash || (seg.cdPhysical && res.traversedMissing)) unverified = true;
            else if (seg.pipeIsolated) okCwds.add(c);
            else if (res.missing) { okCwds.add(res.next); if (seg.separator !== '&&') unverified = true; }
            else { if (res.traversedMissing) unverified = true; okCwds.add(res.next); }
          }
        }
      }
      if (seg.closeParens) {
        for (let k = 0; k < seg.closeParens; k++) {
          if (!cwdStack.length) { unverified = true; cwds = new Set([null]); fallthrough = new Set(); orTrue = new Set(); shortCircuited = false; fallthroughOverflow = false; }
          else ({ cwds, fallthrough, orTrue, shortCircuited, fallthroughOverflow } = cwdStack.pop());
        }
        if (seg.separator === ';' || seg.separator === '\n') {
          if (fallthroughOverflow) unverified = true;
          cwds = addAll(addAll(cwds, fallthrough), orTrue); fallthrough = new Set(); fallthroughOverflow = false; orTrue = new Set(); shortCircuited = false;
        }
        continue;
      }
      if (seg.separator === '&&') {
        if (!shortCircuited) {
          fallthrough = addAll(fallthrough, failCwds, { deferOverflow: true });
          cwds = addAll(okCwds, orTrue); orTrue = new Set();
          if (!cwds.size) shortCircuited = true;
        }
      } else if (seg.separator === '||') {
        orTrue = addAll(orTrue, okCwds);
        if (shortCircuited) { if (fallthroughOverflow) unverified = true; cwds = cap(fallthrough); fallthrough = new Set(); fallthroughOverflow = false; shortCircuited = false; }
        else cwds = cap(failCwds);
      } else if (seg.separator) {
        if (fallthroughOverflow) unverified = true;
        cwds = addAll(addAll(addAll(okCwds, failCwds), fallthrough), orTrue); fallthrough = new Set(); fallthroughOverflow = false; orTrue = new Set(); shortCircuited = false;
      }
      if (!shortCircuited && !cwds.size) cwds.add(null);
    }
    if (cwdStack.length) unverified = true;
  }
  return { unverified, conflict };
}
