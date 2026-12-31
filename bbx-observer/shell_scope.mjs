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
  if (name === 'true' || name === 'false' || name === 'pwd') return !args.length;
  if (name === 'echo') return args.every(plain);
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

// Unknown syntax never grants prose. Keep independent path evidence for conflict
// reporting, including paths embedded in scripts and --option=value arguments.
const embeddedPath = /(?:^|[\s'"`(,=;:])((?:file:\/\/\/|~\/|\/|\.\.?\/|[\w.-]+\/)[^'"`\s(),;]+)/g;
const nonFileUrl = /\b(?!file:\/\/)[a-z][a-z0-9+.-]*:\/\/[^\s'"`(),;]*/gi;
const systemBinPrefixRe = /^\/(?:usr\/(?:local\/)?s?bin|s?bin|opt\/homebrew\/bin)\//;
const shellWrappers = new Set(['env', 'command', 'exec', 'time', 'nohup']);
const attachedPatterns = [
  /^-[A-Za-z]((?:\/|\.\.?\/|~\/).+)$|^-[A-Za-z]+((?:\.\.?\/|~\/).+)$/,
  /^-[A-Za-z]([A-Za-z0-9._@-]+\/.+)$/, /^-[A-Za-z]{2}([A-Za-z0-9._@-]+\/.+)$/,
  /^-[A-Za-z]([A-Za-z0-9_-]*\.[A-Za-z0-9._-]+)$/, /^-[A-Za-z]{2}([A-Za-z0-9_-]*\.[A-Za-z0-9._-]+)$/,
  /^-[A-Za-z]*f([A-Za-z0-9._-]+)$/,
];
function collectEvidence(words, seg, { includeFirst = false, heredoc = false } = {}) {
  const paths = new Set(seg.readOps);
  let progPos = 0;
  if (!includeFirst && !heredoc) {
    while (progPos < words.length) {
      const wv = words[progPos].value;
      if (shellWrappers.has(wv)) { progPos++; while (progPos < words.length && /^-[A-Za-z0-9-]+$/.test(words[progPos].value)) progPos++; continue; }
      if (/^[A-Za-z_][A-Za-z0-9_]*=/.test(wv)) { progPos++; continue; }
      break;
    }
  }
  for (const [index, word] of words.entries()) {
    const v = word.value;
    if (!includeFirst && !heredoc && index === progPos && !word.hasGlob && systemBinPrefixRe.test(v) && !/[\s'"`(),;=:]/.test(v)) continue;
    if (word.hasGlob && word.globDir) seg.globDirs.push(word.globDir);
    if (!heredoc && !word.hasGlob && !v.startsWith('-') && !/[\x00-\x1f\x7f]/.test(v) &&
        !/^[a-z][a-z0-9+.-]*:\/\//i.test(v.replace(/^file:\/\//i, '')) &&
        ((v.includes('/') && !/[()'"`;=]/.test(v) && !/\s\/\s/.test(v)) || ((includeFirst || index) && /^[\w.@+-]+$/.test(v)))) {
      paths.add(pathValue(word));
    }
    for (const re of attachedPatterns) { const m = re.exec(v); if (m) paths.add(m[1] ?? m[2]); }
    const eq = v.indexOf('=');
    if (eq > 0 && /^[\w./~@+-]+$/.test(v.slice(eq + 1))) paths.add(v.slice(eq + 1));
    const scan = v.replace(nonFileUrl, ' ');
    for (const match of scan.matchAll(embeddedPath)) paths.add(match[1]);
    for (const match of scan.matchAll(/(['"])((?:\/|~\/|\.\.?\/)[^'"\n]+)\1/g)) paths.add(match[2]);
  }
  seg.readOps = [...paths];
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
    let valid = cmd.syntaxOk && !cmd.openParens && !cmd.closeParens && ['', '&&', ';', '\n'].includes(cmd.separator);
    let hasStdinRedirect = false;
    for (const token of cmd.tokens) {
      const word = { raw: token.raw, ...decodeShellWord(token.raw) };
      all.push(word);
      if (!token.redirect) { words.push(word); continue; }
      if (token.redirect.includes('<')) hasStdinRedirect = true;
      if (!pathWord(word) || !['<', '>', '>>'].includes(token.redirect)) {
        valid = false;
        word.badRedirect = true;
        if (/^\d*<<-?$/.test(token.redirect)) {
          word.badRedirectHandled = true;
        } else if (/^\d*<<<$/.test(token.redirect)) {
          word.isHereString = true;
        } else if (pathWord(word)) {
          seg.shellOps[token.redirect.includes('>') ? 'writeOps' : 'readOps'].push(pathValue(word));
          word.badRedirectHandled = true;
        }
        continue;
      }
      const bucket = token.redirect === '<' ? seg.shellOps.readOps : seg.shellOps.writeOps;
      bucket.push(pathValue(word));
      word.consumed = true;
    }
    const direct = directBbx(words);
    const program = words[0]?.value ?? '';
    const hasStdin = hasPipeIn || hasStdinRedirect;
    const recognized = direct || inspectCommand(words, seg, hasStdin);
    if (direct || /bbx[-_]runtime/i.test(program)) hasBbx = true;
    else if (!recognized && program !== 'git') {
      const joined = words.map(w => w.value).join(' ');
      if (rawBbx(joined) || rawBbx(joined.replace(/\\\n|['"\\]/g, ''))) hasBbx = true;
    }
    if (direct && (commands.length !== 1 || cmd.separator || words.length !== all.length || !words.every(plain))) valid = false;
    if (cmd.heredocBodies?.length) valid = false;
    if (!valid || !recognized) {
      unverified = true;
      for (const word of all) if (word.badRedirect && !word.badRedirectHandled) collectEvidence([word], seg, { includeFirst: !word.isHereString });
      if (!recognized) { const ew = all.filter(w => !w.consumed && !w.badRedirect); if (ew.length) collectEvidence(ew, seg); }
      if (cmd.heredocBodies?.length) collectEvidence(cmd.heredocBodies.map(b => ({ value: b, raw: b, hasGlob: false })), seg, { heredoc: true });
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
  const advance = async (value, base, { physical = false, git = false, requireExisting = false }) => {
    const path = resolveOperand(value, base, homeRoot);
    if (!path || safePseudoDevices.has(path)) { unverified = true; return { next: null, missing: false }; }
    const checked = await verifyTargetPath(path, false);
    const ok = apply(checked);
    if (!git && /(?:^|\/)\.\.(?:\/|$)/.test(value)) {
      const logical = await verifyTargetPath(resolve(path), false);
      if (!apply(logical) || !ok) return { next: null, missing: Boolean(checked.missing) };
      if (logical.physicalPath !== checked.physicalPath) { unverified = true; return { next: null, missing: false }; }
    }
    if (!ok) return { next: null, missing: Boolean(checked.missing) };
    if (requireExisting && checked.missing) { unverified = true; return { next: null, missing: true }; }
    return { next: git || physical ? checked.physicalPath : resolve(path), missing: Boolean(checked.missing) };
  };
  for (const call of shellCalls) {
    if (call.unverified || call.explicitCwdUnverified) unverified = true;
    const initialCwd = call.explicitCwd ?? defaultBaseCwd ?? null;
    if (!initialCwd) unverified = true;
    else apply(await verifyTargetPath(initialCwd, false));
    let cwd = initialCwd, altCwd = null, missingOrigin = null, resumeCwd = null, preAndCwd = null;
    const cwdStack = [], segments = call.segments ?? [];
    for (const [index, seg] of segments.entries()) {
      for (let k = 0; k < (seg.openParens ?? 0); k++) {
        cwdStack.push({ cwd, altCwd, missingOrigin, resumeCwd, preAndCwd });
        altCwd = null; missingOrigin = null; resumeCwd = null; preAndCwd = null;
      }
      const activeCwds = altCwd && altCwd !== cwd ? [cwd, altCwd] : [cwd];
      for (const c of activeCwds) {
        if (c === null) unverified = true;
        for (const path of seg.shellOps.readOps) await check(path, c, 'read');
        for (const path of seg.shellOps.writeOps) await check(path, c, 'write');
        let base = c;
        for (const dir of seg.gitDirs) base = (await advance(dir.path, base, { git: true })).next;
        for (const path of seg.readOps) await check(path, base, 'read');
        for (const path of seg.recursiveReadOps) await check(path, base, 'recursive');
        for (const path of seg.globDirs) await check(path, base, 'glob');
      }
      const origCwd = cwd;
      let cdSucceeded = true, cdNext = cwd;
      if (seg.cdTarget !== undefined) {
        const res = await advance(seg.cdTarget, cwd, { physical: seg.cdPhysical, requireExisting: seg.separator !== '&&' && !seg.pipeIsolated });
        if (!seg.pipeIsolated) { cdSucceeded = res.next !== null; cdNext = res.next; if (res.missing && missingOrigin === null) missingOrigin = origCwd; altCwd = null; }
      }
      if (seg.closeParens) {
        for (let k = 0; k < seg.closeParens; k++) {
          if (!cwdStack.length) { unverified = true; cwd = null; altCwd = null; missingOrigin = null; resumeCwd = null; preAndCwd = null; }
          else ({ cwd, altCwd, missingOrigin, resumeCwd, preAndCwd } = cwdStack.pop());
        }
        continue;
      }
      if (seg.separator === '&&') {
        if (preAndCwd === null) preAndCwd = origCwd;
        if (resumeCwd !== null && seg.cdTarget === undefined) { altCwd = resumeCwd; resumeCwd = null; cwd = origCwd; }
        else cwd = cdSucceeded ? cdNext : null;
      } else if (seg.separator === '||') {
        if (cdSucceeded && seg.cdTarget !== undefined && !seg.pipeIsolated) resumeCwd = cdNext;
        cwd = seg.cdTarget !== undefined ? origCwd : (preAndCwd ?? origCwd); preAndCwd = null;
      } else {
        if (missingOrigin !== null) { if (index + 1 < segments.length) unverified = true; cwd = missingOrigin; missingOrigin = null; }
        else { cwd = cdSucceeded ? cdNext : origCwd; if (resumeCwd !== null) { altCwd = resumeCwd; resumeCwd = null; } }
        preAndCwd = null;
      }
    }
    if (cwdStack.length) unverified = true;
  }
  return { unverified, conflict };
}
