import { dirname, join, resolve } from 'node:path';
import { MAX_JSONL_LINE_BYTES } from './config.mjs';
import { authenticate, isLock, parseSubagentLock, transcriptLines } from './lock.mjs';
import { QueryError, agyDetailId, branch, commitOid, count, detailId, goalSummary, identifier, localPath,
  positiveCount, shortText } from './projection.mjs';
import { JsonlTailCursor, compileHostPathChecker, decode, hash, resolvePhysicalPath, resolveTrustedGuidanceRoots,
  roots, systemPath, verifyRecursiveDirectoryScope, verifyRepoAliases, withFile } from './vault.mjs';
import { createTraceCaches, detailBuffer, embedded, fact, invalid, list, object, stamp, tokens } from './trace_common.mjs';
import { decodeShellWord, evaluateShellCalls, inspectShellSegments, joinRawPosix, splitShellCommands } from './shell_scope.mjs';

const transcript = id => join(roots().brain, id, '.system_generated/logs/transcript.jsonl');

export async function headerAt(conv_id, caches = createTraceCaches()) {
  if (!agyDetailId(conv_id)) throw invalid();
  const path = transcript(conv_id);
  return withFile(path, async ({ dev, ino, size }, range) => {
    const cached = caches.headers.get(path);
    if (cached && cached.dev === dev && cached.ino === ino && size >= cached.offset &&
        hash(await range(0, cached.offset)) === cached.digest) return cached.header;
    const rows = [];
    let offset = 0, position = 0, length = 0, parts = [];
    while (position < size && rows.length < transcriptLines) {
      const chunk = await range(position, Math.min(65536, size - position));
      let start = 0;
      while (start < chunk.length && rows.length < transcriptLines) {
        const lf = chunk.indexOf(10, start), end = lf === -1 ? chunk.length : lf;
        length += end - start;
        if (length > MAX_JSONL_LINE_BYTES) throw new QueryError('OUTPUT_LIMIT');
        parts.push(chunk.subarray(start, end));
        if (lf === -1) break;
        const row = decode(Buffer.concat(parts, length));
        rows.push(row);
        offset = position + lf + 1;
        const { kind, lock } = authenticate(rows);
        if (lock || row?.type === 'PLANNER_RESPONSE' || rows.length === transcriptLines) {
          const headerAt = stamp(lock ? row.created_at : rows[0]?.created_at);
          const header = fact('agy_header', conv_id, { conv_id, kind, lock, headerAt }, headerAt, localPath(lock?.repo) ?? null);
          caches.headers.set(path, { dev, ino, offset, digest: hash(await range(0, offset)), header });
          return header;
        }
        start = lf + 1;
        parts = [];
        length = 0;
      }
      position += chunk.length;
    }
    return null;
  });
}

function unquote(value) {
  for (let i = 0; i < 2 && typeof value === 'string' && value.trimStart().startsWith('"'); i++) value = embedded(value);
  return value;
}

function argumentObject(value) {
  for (let i = 0; i < 2 && typeof value === 'string'; i++) value = embedded(value);
  return object(value) ? value : null;
}

// Multiple spellings in one envelope leave the effective operand ambiguous.
function operand(input, keys, absent) {
  const present = keys.filter(key => Object.hasOwn(input, key));
  if (present.length > 1) return null;
  return present.length ? input[present[0]] : absent;
}

const bbxServer = name => typeof name === 'string' && (name === 'bbx' || name.endsWith('_bbx'));
const isPythonBin = token => /(?:^|\/)python(?:\d+(?:\.\d+)*)?$/i.test(token ?? '');
const bbxSubagents = new Set(['bbx-squad-lead', 'bbx-deputy-lead', 'bbx-codex-relay']);
const validDelegateActions = new Set(['open', 'shrink', 'escalate', 'takeover', 'abort']);
const hostFileReads = new Set([
  'find_by_name', 'grep_search', 'list_dir', 'read_file', 'view_code_item', 'view_file', 'view_file_outline',
]);
const hostRecursiveReadTools = new Set(['find_by_name', 'grep_search']);
const hostFileEdits = new Set([
  'move_file', 'rename_file', 'move_directory', 'rename_directory', 'delete_directory', 'delete_file',
  'remove_directory', 'remove_file', 'apply_patch', 'applypatch', 'copy_file', 'create_directory', 'create_file',
  'edit_file', 'multi_replace_file_content', 'replace_file_content', 'write_file', 'write_to_file',
]);
const hostPathKeys = new Set([
  'absolutepath', 'directorypath', 'file', 'filepath', 'filepaths', 'path', 'paths', 'searchdirectory',
  'searchpath', 'searchpaths', 'targetfile', 'sourcepath', 'destinationpath', 'targetpath', 'oldpath', 'newpath',
  'source', 'destination',
]);

function extractExplicitCwd(args) {
  const raw = operand(args, ['Cwd', 'cwd', 'WorkingDirectory', 'working_directory'], undefined);
  if (raw === null) return { malformed: true };
  if (raw === undefined) return {};
  const path = unquote(raw);
  if (typeof path !== 'string') return { malformed: true };
  if (!path.trim()) return {};
  if (!path.startsWith('/') || /[\x00-\x1f\x7f]/.test(path) || !localPath(resolve(path))) {
    return { unverified: true };
  }
  const normalized = path.replace(/\/+/g, '/');
  return resolve(path) === path ? { cwd: normalized } : { cwd: normalized, unverified: true };
}

function hostFileEvidence(toolLower, args) {
  const cwdInfo = extractExplicitCwd(args);
  if (cwdInfo.malformed) return null;
  const cwds = cwdInfo.cwd ? [cwdInfo.cwd] : [];
  const readTargets = [], recursiveReadTargets = [], writeTargets = [];
  let unverified = Boolean(cwdInfo.unverified);
  const isRead = hostFileReads.has(toolLower);
  const isRecursiveRead = hostRecursiveReadTools.has(toolLower) ||
    (toolLower === 'list_dir' && Boolean(args.Recursive ?? args.recursive));
  const bucket = isRead ? (isRecursiveRead ? recursiveReadTargets : readTargets) : writeTargets;
  let sawPathField = false;
  for (const [k, rawVal] of Object.entries(args)) {
    const normKey = k.toLowerCase().replaceAll('_', '');
    if (!hostPathKeys.has(normKey)) continue;
    sawPathField = true;
    const values = Array.isArray(rawVal) ? rawVal : [rawVal];
    if (!values.length) {
      unverified = true;
      continue;
    }
    for (const item of values) {
      const p = unquote(item);
      if (typeof p !== 'string' || !p.trim() || /[\x00-\x1f\x7f]/.test(p)) return null;
      if (p.startsWith('~')) {
        unverified = true;
        continue;
      }
      if (p.startsWith('/')) {
        const rawAbs = joinRawPosix(null, p);
        if (rawAbs && localPath(resolve(rawAbs))) bucket.push(rawAbs);
        if (!localPath(p) || resolve(p) !== p) unverified = true;
      } else if (cwdInfo.cwd) {
        const rawAbs = joinRawPosix(cwdInfo.cwd, p);
        if (rawAbs && localPath(resolve(rawAbs))) bucket.push(rawAbs);
        else unverified = true;
      } else {
        unverified = true;
      }
    }
  }
  if (!sawPathField && isRecursiveRead && cwdInfo.cwd) recursiveReadTargets.push(cwdInfo.cwd);
  if (!sawPathField && !cwds.length) unverified = true;
  return { cwds, readTargets, recursiveReadTargets, writeTargets, unverified };
}

function invokeSubagentEvidence(args) {
  const rawSubagents = operand(args, ['Subagents', 'subagents'], undefined);
  if (rawSubagents === null) return null;
  let specs = [args];
  if (rawSubagents !== undefined) {
    if (!Array.isArray(rawSubagents) || !rawSubagents.length) return null;
    if (['TypeName', 'typeName', 'type_name', 'Prompt', 'prompt'].some(k => Object.hasOwn(args, k))) return null;
    specs = rawSubagents;
  }
  const repos = [], cwds = [];
  let unverified = false;
  for (const entry of specs) {
    const spec = argumentObject(entry);
    if (!spec) return null;
    const rawType = operand(spec, ['TypeName', 'typeName', 'type_name'], undefined);
    const rawPrompt = operand(spec, ['Prompt', 'prompt'], undefined);
    const rawWs = operand(spec, ['Workspace', 'workspace'], undefined);
    if (rawType === null || rawPrompt === null || rawWs === null) return null;
    const agent = rawType === undefined ? '' : unquote(rawType);
    const prompt = rawPrompt === undefined ? undefined : unquote(rawPrompt);
    const ws = rawWs === undefined ? undefined : unquote(rawWs);
    if (typeof agent !== 'string' || (prompt !== undefined && typeof prompt !== 'string') ||
        (ws !== undefined && typeof ws !== 'string')) return null;
    if (ws && ws.trim() && !['inherit', 'branch', 'share'].includes(ws.trim())) {
      if (localPath(ws) && resolve(ws) === ws) cwds.push(ws);
      else unverified = true;
    }
    const role = agent.trim().toLowerCase();
    const trimmed = typeof prompt === 'string' ? prompt.trimStart() : '';
    const firstLine = trimmed ? (trimmed.split(/\r?\n/, 1)[0] ?? '') : '';
    const hasLockToken = typeof prompt === 'string' &&
      (firstLine.startsWith('[SUBAGENT_LOCK') || prompt.includes('[SUBAGENT_LOCK') || prompt.includes('"bbx_relay"'));
    if (bbxSubagents.has(role) || hasLockToken) {
      let lock = parseSubagentLock(firstLine);
      if (!lock && trimmed.startsWith('{')) {
        const relay = argumentObject(trimmed);
        const relayLine = typeof relay?.prompt === 'string' ? (relay.prompt.trimStart().split(/\r?\n/, 1)[0] ?? '') : '';
        lock = parseSubagentLock(relayLine);
      }
      if (!lock || !localPath(lock.repo) || resolve(lock.repo) !== lock.repo) unverified = true;
      else repos.push(lock.repo);
    }
  }
  return { repos, cwds, unverified };
}

const bbxCliSpecs = {
  branch: { pos: [], boolFlags: new Set(['--reset']) },
  delegate: { pos: [], boolFlags: new Set() },
  lead: { pos: [], boolFlags: new Set() },
  submit: { pos: [], boolFlags: new Set() },
  wait: { pos: [], boolFlags: new Set() },
  abort: { pos: [], boolFlags: new Set() },
  review: { pos: [], boolFlags: new Set(['--multi-agent', '--no-multi-agent']) },
  exec: { pos: [], boolFlags: new Set(['--multi-agent']) },
  consult: { pos: [], boolFlags: new Set(['--multi-agent']) },
  'merge-main': { pos: ['branch', 'verified_sha'], boolFlags: new Set(['--cleanup']), closedFlags: new Set(['--cleanup']) },
  'merge-branch': { pos: ['branch', 'verified_sha'], boolFlags: new Set(['--cleanup']), closedFlags: new Set(['--cleanup']) },
  run: { pos: ['run_id', 'slice_id'], boolFlags: new Set(['--auto-stage', '--continue', '--fresh-session', '--rebase-target']) },
  reverify: { pos: ['run_id', 'slice_id'], boolFlags: new Set(['--auto-stage']) },
  'update-spec': { pos: ['run_id', 'slice_id'], boolFlags: new Set() },
  recast: { pos: ['run_id', 'slice_id'], boolFlags: new Set() },
  'land-batch': { pos: ['run_id'], boolFlags: new Set(['--handoff']), closedFlags: new Set(['--handoff']) },
  gc: { pos: [], boolFlags: new Set(['--apply']), closedFlags: new Set(['--apply']) },
};

// Only a single literal argv can establish a CLI target. Other commands carry
// their shell evidence into the per-step ownership check.
function cliTool(args) {
  const cwdInfo = extractExplicitCwd(args);
  if (cwdInfo.malformed) return null;
  const cwds = cwdInfo.cwd ? [cwdInfo.cwd] : [];
  const rawLine = unquote(operand(args, ['CommandLine', 'commandLine', 'command_line', 'command']));
  if (typeof rawLine !== 'string' || /[\x00-\x08\x0b-\x1f\x7f]/.test(rawLine)) return null;
  const line = rawLine.trim();
  if (!line) return null;
  const shellInfo = inspectShellSegments(line);
  const shell = {
    explicitCwd: cwdInfo.cwd ?? null,
    explicitCwdUnverified: Boolean(cwdInfo.unverified),
    segments: shellInfo.segments,
    unverified: Boolean(shellInfo.unverified || cwdInfo.unverified),
  };
  const attachMeta = obj => ({
    ...obj,
    ...(cwds.length ? { cwds } : {}),
    ...(!shellInfo.hasBbx || shellInfo.segments.length ? { shell } : {}),
  });
  if (!shellInfo.hasBbx) {
    if (Object.hasOwn(args, 'repo')) return null;
    return shell.unverified ? attachMeta({ unverified: true }) : attachMeta({});
  }
  if (Object.hasOwn(args, 'repo')) return attachMeta({ unverified: true });
  const cmds = splitShellCommands(line);
  if (cmds.length !== 1) return attachMeta({ unverified: true });
  const [singleCmd] = cmds;
  if (!singleCmd.syntaxOk || singleCmd.separator !== '' || singleCmd.openParens > 0 ||
      singleCmd.closeParens > 0 || singleCmd.heredocBodies.length > 0 || !singleCmd.tokens.length) {
    return attachMeta({ unverified: true });
  }
  const rawArgv = [];
  for (const [tokIdx, tok] of singleCmd.tokens.entries()) {
    if (tok.redirect || tok.isHeredoc) return attachMeta({ unverified: true });
    if (tokIdx > 0 && (tok.raw === '~' || tok.raw.startsWith('~/'))) {
      return attachMeta({ unverified: true });
    }
    const decoded = decodeShellWord(tok.raw);
    if (!decoded.literal || decoded.hasGlob) return attachMeta({ unverified: true });
    rawArgv.push(decoded.value);
  }
  let argv = rawArgv;
  const viaPython = isPythonBin(argv[0]);
  if (viaPython) {
    let idx = 1;
    while (idx < argv.length && /^-[BEISs]+$/.test(argv[idx])) idx++;
    if (argv[idx] === '--') idx++;
    argv = argv.slice(idx);
  }
  const [program, verb] = argv;
  const validEntry = viaPython
    ? /(?:^|\/)(?:assembly\/bbx_cli\.py|bin\/bbx|bbx(?:\.py|_cli\.py)?)$/.test(program ?? '')
    : /(?:^|\/)(?:bbx|bbx\.py|bbx_cli\.py)$/.test(program ?? '');
  if (!validEntry || !/^[a-z][a-z0-9_-]*$/.test(verb ?? '')) return attachMeta({ unverified: true });
  if (verb === 'status') {
    const pos = [];
    let selectedBranch, probeOrStats = false;
    for (let i = 2; i < argv.length; i++) {
      const arg = argv[i];
      if (arg === '--pool' || arg === '--history') continue;
      if (arg === '--probe' || arg === '--stats') {
        probeOrStats = true;
        continue;
      }
      if (arg === '--branch' || arg.startsWith('--branch=')) {
        const value = arg === '--branch' ? argv[++i] : arg.slice('--branch='.length);
        if (selectedBranch || !branch(value)) return attachMeta({ unverified: true });
        selectedBranch = value;
        continue;
      }
      if (arg.startsWith('-')) return attachMeta({ unverified: true });
      pos.push(arg);
    }
    const [repo, runId, sliceId, ...extra] = pos;
    if (!repo || !localPath(repo) || resolve(repo) !== repo) return attachMeta({ unverified: true });
    if ((selectedBranch && (probeOrStats || runId !== undefined)) ||
        extra.length || (runId !== undefined && !identifier(runId)) ||
        (sliceId !== undefined && !identifier(sliceId))) {
      return attachMeta({ unverified: true, repo });
    }
    if (shell.unverified) return attachMeta({ unverified: true, repo });
    return { ...(cwds.length ? { cwds } : {}), tool: 'bbx_status', params: { repo } };
  }
  const cliSpec = Object.hasOwn(bbxCliSpecs, verb) ? bbxCliSpecs[verb] : { pos: [], boolFlags: new Set() };
  const rawPos = [], parsedOpts = [], repoOptVals = [];
  const tryKnownRepo = () => {
    const cand = repoOptVals[0] ?? rawPos[0];
    return cand && localPath(cand) && resolve(cand) === cand ? cand : undefined;
  };
  let endFlags = false;
  for (let idx = 2; idx < argv.length; idx++) {
    const token = argv[idx];
    if (!endFlags && token === '--') {
      endFlags = true;
      continue;
    }
    if (!endFlags && token.startsWith('-')) {
      if (!/^--[a-z][a-z0-9_-]*(?:=.*)?$/.test(token)) {
        const knownRepo = tryKnownRepo();
        return attachMeta(knownRepo ? { unverified: true, repo: knownRepo } : { unverified: true });
      }
      const eq = token.indexOf('=');
      const optName = eq >= 0 ? token.slice(0, eq) : token;
      if (optName === '--repo') {
        const rVal = eq >= 0 ? token.slice(eq + 1) : (idx + 1 < argv.length && !argv[idx + 1].startsWith('-') ? argv[++idx] : null);
        if (!rVal) return attachMeta({ unverified: true });
        repoOptVals.push(rVal);
        continue;
      }
      if (cliSpec.closedFlags && !cliSpec.closedFlags.has(optName)) {
        const knownRepo = tryKnownRepo();
        return attachMeta(knownRepo ? { unverified: true, repo: knownRepo } : { unverified: true });
      }
      if (cliSpec.boolFlags.has(optName)) {
        if (eq >= 0) {
          const knownRepo = tryKnownRepo();
          return attachMeta(knownRepo ? { unverified: true, repo: knownRepo } : { unverified: true });
        }
        parsedOpts.push([optName, true]);
        continue;
      }
      const val = eq >= 0 ? token.slice(eq + 1)
        : (idx + 1 < argv.length && !argv[idx + 1].startsWith('-') ? argv[++idx] : null);
      parsedOpts.push([optName, val]);
      continue;
    }
    rawPos.push(token);
  }
  if (repoOptVals.length > 1) return attachMeta({ unverified: true });
  const repo = repoOptVals.length === 1 ? repoOptVals[0] : rawPos[0];
  const restPos = repoOptVals.length === 1 ? rawPos : rawPos.slice(1);
  if (!repo || !localPath(repo) || resolve(repo) !== repo) return attachMeta({ unverified: true });
  if (restPos.length !== cliSpec.pos.length) return attachMeta({ unverified: true, repo });
  const params = { repo };
  for (const [posIdx, posKind] of cliSpec.pos.entries()) {
    const val = restPos[posIdx];
    if (posKind === 'branch') {
      if (!branch(val)) return attachMeta({ unverified: true, repo });
      params.call_branch = val;
    } else if (posKind === 'verified_sha') {
      const oid = commitOid(val);
      if (!oid) return attachMeta({ unverified: true, repo });
      params.verified_sha = oid;
    } else if (posKind === 'run_id') {
      if (!identifier(val)) return attachMeta({ unverified: true, repo });
      params.run_id = val;
    } else if (posKind === 'slice_id') {
      if (!identifier(val)) return attachMeta({ unverified: true, repo });
      params.slice_id = val;
    }
  }
  for (const [optName, value] of parsedOpts) {
    if (optName === '--plan') {
      if (Object.hasOwn(params, 'plan') || !localPath(value) || resolve(value) !== value) {
        return attachMeta({ unverified: true, repo });
      }
      params.plan = value;
    } else if (verb === 'delegate' && optName === '--action') {
      if (Object.hasOwn(params, 'delegate_action') || !validDelegateActions.has(value)) {
        return attachMeta({ unverified: true, repo });
      }
      params.delegate_action = value;
    } else if ((verb === 'delegate' || verb === 'review') && optName === '--branch') {
      if (Object.hasOwn(params, 'call_branch') || !shortText(value)) {
        return attachMeta({ unverified: true, repo });
      }
      params.call_branch = value;
    }
  }
  if (shell.unverified) return attachMeta({ unverified: true, repo });
  return { ...(cwds.length ? { cwds } : {}), tool: 'bbx_' + verb.replaceAll('-', '_'), params };
}

// CLI and MCP calls share target validation. A null result invalidates the
// whole step, including any otherwise local sibling call.
function tools(row) {
  if (row.tool_calls != null && !Array.isArray(row.tool_calls)) return null;
  const items = [], bbx = [], hostRepos = [], hostCwds = [], hostReads = [], hostRecursiveReads = [], hostWrites = [], hostShells = [];
  let unverified = false;
  for (const call of list(row.tool_calls)) {
    const raw = unquote(call?.name);
    if (typeof raw !== 'string' || !raw.trim()) return null;
    const name = raw.trim(), lower = name.toLowerCase();
    const lazy = name === 'call_mcp_tool', cli = name === 'run_command';
    if (lower === 'invoke_subagent') {
      const args = argumentObject(operand(call, ['arguments', 'args'], {}));
      if (!args) return null;
      const sub = invokeSubagentEvidence(args);
      if (!sub) return null;
      hostRepos.push(...sub.repos);
      hostCwds.push(...sub.cwds);
      if (sub.unverified) unverified = true;
      continue;
    }
    if (lower === 'run_workflow') {
      const args = argumentObject(operand(call, ['arguments', 'args'], {}));
      if (!args) return null;
      const wfCwd = extractExplicitCwd(args);
      if (wfCwd.malformed) return null;
      if (wfCwd.cwd) hostCwds.push(wfCwd.cwd);
      if (wfCwd.unverified) unverified = true;
      continue;
    }
    if (hostFileReads.has(lower) || hostFileEdits.has(lower)) {
      const args = argumentObject(operand(call, ['arguments', 'args'], {}));
      if (!args) return null;
      const fileEv = hostFileEvidence(lower, args);
      if (!fileEv) return null;
      hostCwds.push(...fileEv.cwds);
      hostReads.push(...fileEv.readTargets);
      hostRecursiveReads.push(...fileEv.recursiveReadTargets);
      hostWrites.push(...fileEv.writeTargets);
      if (fileEv.unverified) unverified = true;
      continue;
    }
    let server = 'bbx', tool = name;
    if (!lazy && !cli) {
      const split = name.lastIndexOf('_bbx_');
      if (split >= 0 && bbxServer(name.slice(0, split))) tool = name.slice(split + 1);
      else if (!name.startsWith('bbx_')) continue;
    }
    let args = argumentObject(operand(call, ['arguments', 'args'], {}));
    if (!args) return null;
    if (cli) {
      const parsed = cliTool(args);
      if (!parsed) return null;
      if (parsed.cwds?.length) hostCwds.push(...parsed.cwds);
      if (parsed.shell) hostShells.push(parsed.shell);
      if (parsed.unverified) {
        unverified = true;
        if (parsed.repo) bbx.push({ server_name: 'bbx', repo: parsed.repo });
        continue;
      }
      if (!parsed.tool) continue;
      tool = parsed.tool;
      args = parsed.params;
    } else if (lazy) {
      server = unquote(operand(args, ['ServerName', 'serverName']));
      tool = unquote(operand(args, ['ToolName', 'toolName']));
    }
    if (typeof server !== 'string' || !server || !identifier(tool)) return null;
    const isBbx = bbxServer(server);
    const item = { server_name: isBbx ? 'bbx' : identifier(server), tool_name: tool, call_id: detailId(call.id) ?? null };
    if (!item.server_name) continue;
    if (isBbx) {
      if (!tool.startsWith('bbx_')) return null;
      const params = lazy ? argumentObject(operand(args, ['Arguments', 'arguments', 'ToolArguments'], args)) : args;
      if (!params || (params !== args && Object.hasOwn(args, 'repo'))) return null;
      for (const key of ['plan', 'repo']) {
        if (!Object.hasOwn(params, key)) continue;
        const path = unquote(params[key]);
        if (localPath(path) && resolve(path) === path) item[key] = path;
        else if (key === 'repo') return null;
      }
      if (tool === 'bbx_delegate') {
        const rawAction = Object.hasOwn(params, 'delegate_action') ? params.delegate_action
          : (Object.hasOwn(params, 'action') ? unquote(params.action) : undefined);
        if (rawAction !== undefined) {
          if (!validDelegateActions.has(rawAction)) return null;
          item.delegate_action = rawAction;
        }
      }
      if (tool === 'bbx_delegate' || tool === 'bbx_review') {
        const rawBranch = Object.hasOwn(params, 'call_branch') ? params.call_branch
          : (Object.hasOwn(params, 'branch') ? unquote(params.branch) : undefined);
        if (rawBranch !== undefined) {
          if (!shortText(rawBranch)) return null;
          item.call_branch = rawBranch;
        }
      }
      if (tool === 'bbx_merge_branch' || tool === 'bbx_merge_main') {
        const rawBranch = Object.hasOwn(params, 'call_branch') ? params.call_branch
          : (Object.hasOwn(params, 'branch') ? unquote(params.branch) : undefined);
        if (rawBranch !== undefined) {
          if (!branch(rawBranch)) return null;
          item.call_branch = rawBranch;
        }
        if (Object.hasOwn(params, 'verified_sha')) {
          const sha = commitOid(unquote(params.verified_sha));
          if (!sha) return null;
          item.verified_sha = sha;
        }
      }
      for (const idKey of ['run_id', 'slice_id']) {
        if (Object.hasOwn(params, idKey) && params[idKey] != null) {
          const idVal = unquote(params[idKey]);
          if (!identifier(idVal)) return null;
          item[idKey] = idVal;
        }
      }
      if (cli) item.via_cli = true;
      bbx.push(item);
    }
    items.push(item);
  }
  return { ...(unverified ? { unverified: true } : {}), items, bbx,
    hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells };
}

// An incomplete error frame can identify an archived issues verdict without proving a pass.
export const isTruncatedIssuesReview = p => p?.ok === false && p.truncated === true &&
  p.evidence_incomplete === true && p.verdict === 'ISSUES_FOUND';

function receipt(row, tool, viaCli = false) {
  const truncatedContent = Array.isArray(row.truncated_fields) && row.truncated_fields.includes('content');
  let contentData = truncatedContent ? null : argumentObject(row.content);
  if (!contentData && viaCli && !truncatedContent && typeof row.content === 'string') {
    const outMatch = /(?:^|\r?\n)Command output:\r?\n([\s\S]+)$/.exec(row.content);
    if (outMatch) contentData = argumentObject(outMatch[1].trim());
  }
  const data = contentData ?? (row.error != null ? argumentObject(row.error) : null);
  const result = {};
  for (const key of ['preflight_event_id', 'instance_id', 'run_id', 'session_id']) {
    if (data?.[key] == null) continue;
    if (!identifier(data[key])) return null;
    result[key] = data[key];
  }
  // Ticket and review fields belong to their respective receipt types.
  if (tool === 'bbx_wait' || tool === 'bbx_review') {
    const wait = tool === 'bbx_wait';
    if (wait) {
      for (const key of ['lease_id', 'slice_id']) {
        if (data?.[key] == null) continue;
        if (!identifier(data[key])) return null;
        result[key] = data[key];
      }
    } else {
      if (data?.ok != null) {
        if (typeof data.ok !== 'boolean') return null;
        result.ok = data.ok;
      }
      const incompleteReview = isTruncatedIssuesReview(data);
      if (incompleteReview) {
        result.truncated = data.truncated;
        result.evidence_incomplete = data.evidence_incomplete;
        if (row.isError === true || data.isError === true) result.isError = true;
      }
      if (data?.verdict != null) {
        if (!['PASS', 'ISSUES_FOUND'].includes(data.verdict) || (data.ok === false && !incompleteReview)) return null;
        result.verdict = data.verdict;
      }
      if (data?.intent_aligned != null) {
        if (typeof data.intent_aligned !== 'boolean' || (data.ok === false && !incompleteReview)) return null;
        result.intent_aligned = data.intent_aligned;
      }
      if (data?.reason != null) {
        if (typeof data.reason !== 'string') return null;
        if (data.reason !== '') {
          if (!identifier(data.reason) || data.ok === true || data.verdict != null) return null;
          result.reason = data.reason;
        }
      }
    }
    for (const key of wait ? ['generation'] : ['round', 'contract_version']) {
      if (data?.[key] == null) continue;
      if (!positiveCount(data[key])) return null;
      result[key] = data[key];
    }
    const flag = wait ? 'timed_out' : 'gate_only_refresh';
    if (data?.[flag] != null) {
      if (typeof data[flag] !== 'boolean') return null;
      result[flag] = data[flag];
    }
    if (wait && data?.pending != null) {
      if (!Array.isArray(data.pending) || !data.pending.every(v => Boolean(identifier(v)))) return null;
      result.pending = data.pending;
    }
    if (!wait && data?.reviewed_sha != null) {
      const sha = commitOid(data.reviewed_sha);
      if (!sha) return null;
      result.reviewed_sha = sha;
    }
  }
  if (tool === 'bbx_delegate' && data) {
    if (data.ok != null) {
      if (typeof data.ok !== 'boolean') return null;
      result.ok = data.ok;
    }
    for (const key of ['delegation_id', 'parent_instance_id']) {
      if (data[key] == null) continue;
      if (!identifier(data[key])) return null;
      result[key] = data[key];
    }
    const rawChildId = data.child_instance_id ?? (data.takeover === true ? data.instance_id : undefined);
    if (rawChildId != null) {
      if (!identifier(rawChildId)) return null;
      result.child_instance_id = rawChildId;
    }
    const rawParentBr = data.parent_branch ?? (data.takeover === true ? data.dest_ref : undefined);
    if (rawParentBr != null) {
      if (!shortText(rawParentBr)) return null;
      result.parent_branch = rawParentBr.replace(/^refs\/heads\//, '');
    }
    const rawChildBr = data.child_branch ?? (data.takeover === true ? data.target_ref : undefined);
    if (rawChildBr != null) {
      if (!shortText(rawChildBr)) return null;
      result.child_branch = rawChildBr.replace(/^refs\/heads\//, '');
    }
    const rawGen = data.generation ?? data.delegation_generation;
    if (rawGen != null) {
      if (!positiveCount(rawGen)) return null;
      result.delegation_generation = rawGen;
    }
  }
  if ((tool === 'bbx_merge_branch' || tool === 'bbx_merge_main') && data) {
    if (Object.hasOwn(data, 'ok') && data.ok !== true) return null;
    if (data.verified_sha != null) {
      const sha = commitOid(data.verified_sha);
      if (!sha) return null;
      result.verified_sha = sha;
    }
    for (const refKey of ['target_ref', 'dest_ref']) {
      if (data[refKey] == null) continue;
      if (!branch(data[refKey])) return null;
      result[refKey] = data[refKey];
    }
  }
  // Branch configuration returns the snapshot directly, without a preflight ID.
  if (tool === 'bbx_branch' && data) {
    if (Object.hasOwn(data, 'ok') && data.ok !== true) return null;
    for (const key of ['branch', 'target_ref']) {
      if (!Object.hasOwn(data, key)) continue;
      if (!shortText(data[key])) return null;
      result[key] = data[key];
    }
    if (data.contract_version != null) {
      if (!Number.isSafeInteger(data.contract_version) || data.contract_version < 1) return null;
      result.contract_version = data.contract_version;
    }
  }
  return result;
}

const normBranchName = value => typeof value === 'string' && value
  ? (!value.includes('/') ? `feat/${value}` : value.replace(/^refs\/heads\//, ''))
  : '';

// A conversation pointer permits inspection only. A deduplicated receipt needs
// an explicit local target and independently established local identities.
function receiptMatch(step, receipts, localIds, delegateAuth = null) {
  if (step.tool_name === 'bbx_delegate') {
    if (step.preflight_event_id != null && receipts.get(step.preflight_event_id) === false) return false;
    const ev = step.preflight_event_id != null ? localIds?.delegateEvents?.get(step.preflight_event_id) : undefined;
    if (ev === false) return false;
    if (!step.repo || !delegateAuth?.hasRepoPath(step.repo)) return undefined;
    if (!delegateAuth.sessionAnchored || !ev || !identifier(step.delegation_id)) return undefined;
    if (step.ok === false ? ev.exit_code === 0 : ev.exit_code !== 0) return undefined;
    if (step.delegate_action && ev.action !== 'delegate_' + step.delegate_action) return undefined;
    if (ev.correlation_id && ev.correlation_id !== step.delegation_id) return undefined;
    const d = localIds?.delegations?.get(step.delegation_id);
    if (!d) return undefined;
    if (step.parent_instance_id !== d.parent_instance_id || step.child_instance_id !== d.child_instance_id) {
      return undefined;
    }
    if (!positiveCount(step.delegation_generation) || step.delegation_generation > d.generation) return undefined;
    if (step.parent_branch && normBranchName(step.parent_branch) !== normBranchName(d.parent_branch)) return undefined;
    if (step.child_branch && normBranchName(step.child_branch) !== normBranchName(d.child_branch)) return undefined;
    if (step.call_branch) {
      const expected = ev.action === 'delegate_open' ? d.parent_branch : d.child_branch;
      if (normBranchName(step.call_branch) !== normBranchName(expected)) return undefined;
    }
    return true;
  }
  if (step.preflight_event_id != null) return receipts.get(step.preflight_event_id);
  if (!step.repo || !localIds) return undefined;
  if (step.tool_name === 'bbx_status' || step.tool_name === 'bbx_help') return undefined;
  if (step.tool_name === 'bbx_review') {
    const sha = commitOid(step.reviewed_sha);
    if (step.ok === false || step.gate_only_refresh !== true || !identifier(step.instance_id) ||
        !localIds.instances?.has(step.instance_id) || !positiveCount(step.round) || !sha) {
      return undefined;
    }
    if (localIds.refreshReviews instanceof Map) {
      const rev = localIds.refreshReviews.get(`${step.instance_id}:${step.round}`);
      if (!rev || rev.reviewed_sha !== sha ||
          (step.call_branch && normBranchName(step.call_branch) !== rev.branch) ||
          ['verdict', 'intent_aligned', 'contract_version'].some(k =>
            step[k] != null && rev[k] != null && step[k] !== rev[k])) {
        return undefined;
      }
    }
    return true;
  }
  const ids = [[step.instance_id, localIds.instances], [step.run_id, localIds.runs],
    [step.session_id, localIds.sessions], [step.lease_id, localIds.leases]].filter(([id]) => id != null);
  const pendingOk = Array.isArray(step.pending) && step.pending.length > 0
    ? localIds.leases instanceof Set && step.pending.every(id => localIds.leases.has(id)) : null;
  if (!ids.length && pendingOk === null) return undefined;
  return (pendingOk ?? true) && ids.every(([id, known]) => known instanceof Set && known.has(id));
}

function newTranscriptIndex() {
  return { valid: true, steps: new Map(), calls: new Map(), rejected: new Map(), previous: null, bytes: 256 };
}

function indexTranscriptLine(index, conv_id, { value: row, error }) {
  const rejectStep = (step_index, info) => {
    index.steps.delete(step_index);
    if (!index.rejected.has(step_index)) index.bytes += Buffer.byteLength(JSON.stringify(info)) + 48;
    index.rejected.set(step_index, info);
  };
  if (error) index.valid = false;
  if (row?.type === 'PLANNER_RESPONSE') {
    index.previous = null;
    const step_index = count(row.step_index);
    const parsed = tools(row);
    const bbxRepos = parsed ? parsed.bbx.filter(item => Object.hasOwn(item, 'repo')).map(item => item.repo) : [];
    const hostRepos = parsed?.hostRepos ?? [];
    const hostCwds = parsed?.hostCwds ?? [];
    const hostReads = parsed?.hostReads ?? [];
    const hostRecursiveReads = parsed?.hostRecursiveReads ?? [];
    const hostWrites = parsed?.hostWrites ?? [];
    const hostShells = parsed?.hostShells ?? [];
    const evidence = { bbxRepos, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells };
    if (step_index == null || index.steps.has(step_index) || index.rejected.has(step_index)) {
      index.valid = false;
      if (step_index != null) {
        const prevStep = index.steps.get(step_index);
        const prevRej = index.rejected.get(step_index);
        const prevBbxRepos = prevRej?.bbxRepos ??
          (prevStep?.bbx_calls ?? (prevStep ? [prevStep] : []))
            .filter(item => Object.hasOwn(item, 'repo'))
            .map(item => item.repo);
        rejectStep(step_index, {
          duplicate: true,
          malformed: Boolean(prevRej?.malformed || !parsed),
          unverified: Boolean(prevRej?.unverified || parsed?.unverified),
          bbxRepos: [...prevBbxRepos, ...bbxRepos],
          hostRepos: [...(prevRej?.hostRepos ?? prevStep?.host_repos ?? []), ...hostRepos],
          hostCwds: [...(prevRej?.hostCwds ?? prevStep?.host_cwds ?? []), ...hostCwds],
          hostReads: [...(prevRej?.hostReads ?? prevStep?.host_reads ?? []), ...hostReads],
          hostRecursiveReads: [...(prevRej?.hostRecursiveReads ?? prevStep?.host_recursive_reads ?? []), ...hostRecursiveReads],
          hostWrites: [...(prevRej?.hostWrites ?? prevStep?.host_writes ?? []), ...hostWrites],
          hostShells: [...(prevRej?.hostShells ?? prevStep?.host_shells ?? []), ...hostShells],
        });
      }
      return;
    }
    if (!parsed || parsed.unverified) {
      rejectStep(step_index, { malformed: !parsed, unverified: Boolean(parsed?.unverified), ...evidence });
      return;
    }
    const { items, bbx } = parsed;
    const stripInternal = ({ via_cli: _, ...rest }) => rest;
    const viaCliFlags = bbx.map(b => Boolean(b.via_cli));
    const step = { conv_id, step_index, created_at: stamp(row.created_at), model: shortText(row.model) ?? null,
      ...tokens(row.token_usage ?? row), tools: items.map(stripInternal),
      ...(hostRepos.length ? { host_repos: [...hostRepos] } : {}),
      ...(hostCwds.length ? { host_cwds: [...hostCwds] } : {}),
      ...(hostReads.length ? { host_reads: [...hostReads] } : {}),
      ...(hostRecursiveReads.length ? { host_recursive_reads: [...hostRecursiveReads] } : {}),
      ...(hostWrites.length ? { host_writes: [...hostWrites] } : {}),
      ...(hostShells.length ? { host_shells: [...hostShells] } : {}) };
    if (bbx.length === 1) Object.assign(step, stripInternal(bbx[0]));
    if (bbx.length > 1) step.bbx_calls = bbx.map(stripInternal);
    index.steps.set(step_index, step);
    index.bytes += Buffer.byteLength(JSON.stringify(step)) + 64;
    const targetCalls = step.bbx_calls ?? (bbx.length ? [step] : []);
    for (const [callIdx, item] of targetCalls.entries()) {
      const binding = { step, item, viaCli: Boolean(viaCliFlags[callIdx]), evidence };
      if (item.call_id) {
        const other = index.calls.get(item.call_id);
        if (index.calls.has(item.call_id)) {
          if (other?.step.bbx_calls) {
            rejectStep(other.step.step_index, { malformed: true, ...other.evidence });
          }
          if (step.bbx_calls) rejectStep(step_index, { malformed: true, ...evidence });
          index.calls.set(item.call_id, null);
        } else index.calls.set(item.call_id, binding);
      } else if (step.bbx_calls) {
        rejectStep(step_index, { malformed: true, ...evidence });
      }
      if (list(row.tool_calls).length === 1 && bbx.length === 1) index.previous = binding;
    }
    return;
  }
  if (row?.type === 'GENERIC') {
    const binding = row.tool_call_id != null ? index.calls.get(row.tool_call_id) : index.previous;
    if (binding?.item.tool_name && index.steps.has(binding.step.step_index)) {
      const { step, item, viaCli, evidence } = binding;
      const fields = receipt(row, item.tool_name, Boolean(viaCli));
      const branchMismatch = Boolean(fields && item.call_branch && fields.target_ref &&
        normBranchName(item.call_branch) !== normBranchName(fields.target_ref));
      if (!fields || branchMismatch || Object.keys(fields).some(k => item[k] != null && item[k] !== fields[k])) {
        rejectStep(step.step_index, { malformed: true, ...evidence });
      } else {
        Object.assign(item, fields);
        index.bytes += Buffer.byteLength(JSON.stringify(fields));
      }
    }
  }
  index.previous = null;
}

async function indexTranscript(conv_id, cache) {
  const path = transcript(conv_id);
  const previous = cache?.get(path);
  cache?.delete(path);
  const cursor = previous?.cursor ?? new JsonlTailCursor();
  let index = previous?.index;
  await cursor.scan(path, line => indexTranscriptLine(index, conv_id, line), () => { index = newTranscriptIndex(); });
  cache?.set(path, { cursor, index, checkpoint: cursor.checkpoint }, index.bytes + Buffer.byteLength(path));
  return index;
}

// The caller supplies independently established ledger ownership by physical step. Never
// promote an entire conversation to the repo of the first matching receipt.
export async function ingestAgySteps(conv_id, { repo, stepRepos, stepWorkspaces = null, singleRepo = false,
  paths = new Set([repo]), receipts = new Map(), anchoredHint = false, localIds = null,
  localReadFiles = [], pathMemo = new Map(), expectedCommon = undefined,
  hasLocalPointer = false, authenticatedLock = undefined }, caches = createTraceCaches()) {
  if (!localPath(repo) || !(stepRepos instanceof Map)) throw invalid();
  const header = await headerAt(conv_id, caches);
  const auth = header?.payload;
  const locked = auth?.kind === 'locked' && auth.lock.repo === repo;
  const hasDelegateSessionAnchor = Boolean((authenticatedLock ?? locked) || hasLocalPointer || anchoredHint ||
    [...receipts.values()].includes(true));
  const anchored = anchoredHint === true || [...stepRepos.values()].includes(repo) || [...receipts.values()].includes(true);
  if (!locked && !(auth?.kind === 'coordinator' && anchored)) throw invalid();
  const indexed = await indexTranscript(conv_id, caches.transcripts);
  const boundaries = new Set(), conflicts = new Set();
  const candidateRepoPaths = new Set();
  for (const info of indexed.rejected.values()) {
    for (const p of info.bbxRepos ?? []) if (typeof p === 'string') candidateRepoPaths.add(p);
    for (const p of info.hostRepos ?? []) if (typeof p === 'string') candidateRepoPaths.add(p);
  }
  for (const rawStep of indexed.steps.values()) {
    for (const p of rawStep.host_repos ?? []) if (typeof p === 'string') candidateRepoPaths.add(p);
    if (typeof rawStep.repo === 'string') candidateRepoPaths.add(rawStep.repo);
    for (const item of rawStep.bbx_calls ?? []) if (typeof item.repo === 'string') candidateRepoPaths.add(item.repo);
    for (const item of rawStep.tools ?? []) if (typeof item.repo === 'string') candidateRepoPaths.add(item.repo);
  }
  const verifiedRepoPaths = await verifyRepoAliases(paths, candidateRepoPaths, pathMemo);
  const hasRepoPath = target => typeof target === 'string' &&
    (verifiedRepoPaths.has(target) || verifiedRepoPaths.has(systemPath(target)));
  const delegateAuth = { hasRepoPath, sessionAnchored: hasDelegateSessionAnchor };
  const runtimeRoots = roots();
  const ownBrainRoot = join(runtimeRoots.brain, conv_id);
  const agyRoot = dirname(runtimeRoots.brain);
  const homeRoot = dirname(dirname(agyRoot));
  const repoRoots = [...paths];
  const brainRoots = [ownBrainRoot];
  let trustedGuidanceRoots = null;
  let writeChecker = null, readChecker = null;
  const checkCache = new Map();
  const ownsTarget = async (target, allowReadGuidance = false) => {
    const cacheKey = `${allowReadGuidance ? 'r' : 'w'}:${target}`;
    if (checkCache.has(cacheKey)) return checkCache.get(cacheKey);
    if (allowReadGuidance) {
      if (!readChecker) {
        trustedGuidanceRoots ??= await resolveTrustedGuidanceRoots(runtimeRoots, pathMemo);
        readChecker = await compileHostPathChecker({
          repoRoots, brainRoots, otherRoots: trustedGuidanceRoots, exactFiles: localReadFiles,
          expectedCommon, primaryRepo: repo,
        }, pathMemo);
      }
    } else if (!writeChecker) {
      writeChecker = await compileHostPathChecker({
        repoRoots, brainRoots, expectedCommon, primaryRepo: repo,
      }, pathMemo);
    }
    const ok = await (allowReadGuidance ? readChecker : writeChecker)(target);
    checkCache.set(cacheKey, ok);
    return ok;
  };
  const verifyTargetPath = async (rawPath, allowReadGuidance = false) => {
    const walked = await resolvePhysicalPath(rawPath, pathMemo);
    if (!walked.ok) return { ok: false, unverified: true, conflict: false };
    const owned = await ownsTarget(rawPath, allowReadGuidance);
    if (!owned) return { ok: false, unverified: false, conflict: true };
    return {
      ok: true, physicalPath: walked.physicalPath, lexicalPath: walked.lexicalPath,
      missing: walked.missing, isDirectory: walked.isDirectory,
      traversedMissing: walked.traversedMissing, invalidTrailingSlash: walked.invalidTrailingSlash,
    };
  };
  const recursiveCachePrefix = target => target.startsWith(runtimeRoots.brain + '/')
    ? `${repo}:${conv_id}` : String(expectedCommon ?? repo);
  const evaluateHostEvidence = async (stepIndex, {
    hostRepos = [], hostCwds = [], hostReads = [], hostRecursiveReads = [], hostWrites = [], hostShells = [],
  }) => {
    let conflict = false, unverified = false;
    if (hostRepos.some(target => !hasRepoPath(target))) conflict = true;
    for (const target of [...hostCwds, ...hostWrites]) {
      const checked = await verifyTargetPath(target, false);
      if (checked.conflict) conflict = true;
      if (checked.unverified) unverified = true;
    }
    for (const target of hostReads) {
      const checked = await verifyTargetPath(target, true);
      if (checked.conflict) conflict = true;
      if (checked.unverified) unverified = true;
    }
    for (const target of hostRecursiveReads) {
      const scopeOutcome = await verifyRecursiveDirectoryScope(
        target, t => ownsTarget(t, true), t => ownsTarget(t, false), pathMemo, { cachePrefix: recursiveCachePrefix(target) },
      );
      if (scopeOutcome.conflict) conflict = true;
      else if (!scopeOutcome.ok) unverified = true;
    }
    if (hostShells.length) {
      const stepWs = stepWorkspaces?.get(stepIndex);
      const rawStepOwner = stepRepos.get(stepIndex);
      const defaultBaseCwd = (typeof stepWs === 'string' && stepWs.startsWith('/') ? stepWs : null) ??
        (typeof rawStepOwner === 'string' && rawStepOwner.startsWith('/') ? rawStepOwner : null) ??
        (locked ? repo : null);
      const shellOutcome = await evaluateShellCalls({
        shellCalls: hostShells, defaultBaseCwd, homeRoot, verifyTargetPath, ownsTarget, pathMemo, recursiveCachePrefix,
      });
      if (shellOutcome.conflict) conflict = true;
      if (shellOutcome.unverified) unverified = true;
    }
    return { conflict, unverified };
  };
  let complete = indexed.valid;
  function reject(index, conflict = false) {
    complete = false;
    boundaries.add(index);
    if (conflict) conflicts.add(index);
  }
  for (const [step_index, info] of indexed.rejected) {
    const hostCheck = await evaluateHostEvidence(step_index, info);
    const foreignCall = info.bbxRepos.some(target => !hasRepoPath(target)) || hostCheck.conflict;
    reject(step_index, foreignCall);
  }
  const facts = [];
  for (const rawStep of indexed.steps.values()) {
    const stepHostEvidence = {
      hostRepos: rawStep.host_repos ?? [],
      hostCwds: rawStep.host_cwds ?? [],
      hostReads: rawStep.host_reads ?? [],
      hostRecursiveReads: rawStep.host_recursive_reads ?? [],
      hostWrites: rawStep.host_writes ?? [],
      hostShells: rawStep.host_shells ?? [],
    };
    const step = { ...rawStep, tools: rawStep.tools.map(item => ({ ...item })),
      ...(rawStep.bbx_calls ? { bbx_calls: rawStep.bbx_calls.map(item => ({ ...item })) } : {}),
      ...(rawStep.pending ? { pending: [...rawStep.pending] } : {}) };
    delete step.host_repos;
    delete step.host_cwds;
    delete step.host_reads;
    delete step.host_recursive_reads;
    delete step.host_writes;
    delete step.host_shells;
    const owner = stepRepos.get(step.step_index) ?? (locked ? repo : null);
    if (owner !== repo) complete = false;
    const hostCheck = await evaluateHostEvidence(step.step_index, stepHostEvidence);
    if (hostCheck.conflict || hostCheck.unverified) {
      reject(step.step_index, hostCheck.conflict);
      continue;
    }
    const bbxCalls = step.bbx_calls ?? (step.tool_name ? [step] : []);
    if (bbxCalls.some(item => Object.hasOwn(item, 'repo') && !hasRepoPath(item.repo))) {
      reject(step.step_index, true);
      continue;
    }
    if (step.bbx_calls) {
      const group = step.bbx_calls;
      const targetOf = call => {
        if (call.delegation_id && localIds?.delegations?.get(call.delegation_id)) {
          return localIds.delegations.get(call.delegation_id).trace_id;
        }
        if (call.instance_id) return localIds?.traceByInstance?.get(call.instance_id) ?? `inst:${call.instance_id}`;
        if (call.run_id && localIds?.traceByRun?.has(call.run_id)) return localIds.traceByRun.get(call.run_id);
        if (call.lease_id && localIds?.traceByLease?.has(call.lease_id)) return localIds.traceByLease.get(call.lease_id);
        if (call.pending?.length && localIds?.traceByLease) {
          const trees = new Set(call.pending.map(id => localIds.traceByLease.get(id)));
          if (trees.size === 1 && !trees.has(undefined)) return [...trees][0];
        }
        return null;
      };
      const verifiedLocalTreeOf = call => {
        if (!localIds) return null;
        const trees = [];
        if (call.delegation_id != null) {
          const d = localIds.delegations?.get(call.delegation_id);
          if (!d?.trace_id) return null;
          trees.push(d.trace_id);
        }
        if (call.instance_id != null) {
          if (!localIds.instances?.has(call.instance_id)) return null;
          const tid = localIds.traceByInstance?.get(call.instance_id);
          if (!tid) return null;
          trees.push(tid);
        }
        if (call.run_id != null) {
          if (!localIds.runs?.has(call.run_id)) return null;
          const tid = localIds.traceByRun?.get(call.run_id);
          if (!tid) return null;
          trees.push(tid);
        }
        if (call.lease_id != null) {
          if (!localIds.leases?.has(call.lease_id)) return null;
          const tid = localIds.traceByLease?.get(call.lease_id);
          if (!tid) return null;
          trees.push(tid);
        }
        if (Array.isArray(call.pending) && call.pending.length > 0) {
          if (!(localIds.leases instanceof Set) || !call.pending.every(id => localIds.leases.has(id))) return null;
          const pTrees = new Set(call.pending.map(id => localIds.traceByLease?.get(id)));
          if (pTrees.size !== 1 || pTrees.has(undefined)) return null;
          trees.push([...pTrees][0]);
        }
        const unique = new Set(trees);
        return unique.size === 1 ? [...unique][0] : null;
      };
      const matches = group.map(call => receiptMatch(call, receipts, localIds, delegateAuth));
      const foreignReceipt = matches.includes(false);
      const explicitTargets = new Set(group.map(targetOf).filter(Boolean));
      const allVerifiedLocalTrees = !locked && group.every(call => Boolean(verifiedLocalTreeOf(call)));
      const hasCarrier = group.every(call => Boolean(call.instance_id || call.run_id || call.lease_id ||
        call.delegation_id || call.pending?.length || call.preflight_event_id));
      const sameRepo = group.every((call, i) => (!Object.hasOwn(call, 'repo') || hasRepoPath(call.repo)) && matches[i] === true);
      const ids = group.map(call => call.preflight_event_id).filter(Boolean);
      if (!hasCarrier || !sameRepo || (explicitTargets.size > 1 && !allVerifiedLocalTrees) || new Set(ids).size !== ids.length) {
        reject(step.step_index, foreignReceipt);
        continue;
      }
      facts.push(fact('agy_step_meta', conv_id + ':' + step.step_index, step, step.created_at, repo));
      continue;
    }
    const match = receiptMatch(step, receipts, localIds, delegateAuth);
    // Stop meters the workspace even when the tool queried another repository.
    // A missing target needs an independently matched receipt for this exact call.
    const implicit = step.tools.some(item => item.server_name === 'bbx' && !item.repo);
    if (match === false || (implicit && !(step.tool_name && match === true))) complete = false;
    if (match === false) reject(step.step_index, true);
    if (match === false || (owner !== repo && match !== true)) continue;
    facts.push(fact('agy_step_meta', conv_id + ':' + step.step_index, step, step.created_at, repo));
  }
  const totalSteps = indexed.steps.size + [...indexed.rejected.values()].filter(info => !info.duplicate).length;
  const single_repo = singleRepo === true && complete && totalSteps > 0 &&
    [...stepRepos.values()].every(owner => owner === repo);
  const boundary_steps = [...boundaries].sort((a, b) => a - b);
  const conflict_steps = [...conflicts].sort((a, b) => a - b);
  return [fact('agy_header', conv_id, { ...auth, single_repo,
    ...(boundary_steps.length ? { boundary_steps } : {}),
    ...(conflict_steps.length ? { conflict_steps } : {}) }, header.ts, repo), ...facts];
}

export async function sliceAgyTrajectory(conv_id, authGrant, caches = createTraceCaches()) {
  if (!agyDetailId(conv_id) || !(authGrant?.allowedSteps instanceof Set) || typeof authGrant.full !== 'boolean') throw invalid();
  const header = await headerAt(conv_id, caches);
  if (!['locked', 'coordinator'].includes(header?.payload.kind)) throw invalid();
  const { add, finish } = detailBuffer();
  const seen = new Set();
  const cursor = new JsonlTailCursor();
  const stats = await cursor.scan(transcript(conv_id), ({ value: row }) => {
    if (!object(row) || !identifier(row.type)) return;
    const ts = stamp(row.created_at), step_index = count(row.step_index) ?? null;
    if (authGrant.boundarySteps?.has(step_index)) return;
    if (!authGrant.full || authGrant.boundarySteps?.size) {
      if (row.type !== 'PLANNER_RESPONSE' || step_index == null || !authGrant.allowedSteps.has(step_index)) return;
      if (seen.has(step_index)) throw invalid();
      seen.add(step_index);
      const bbx = tools(row)?.bbx;
      if (bbx?.length) for (const call of bbx) add({ kind: row.type, ts, step_index, summary: call.tool_name });
      return;
    }
    const lockRow = isLock(row);
    const summary = lockRow ? '队长会话绑定' : goalSummary(row.content);
    if (summary == null) return;
    const step = { kind: row.type, ts, step_index, summary };
    const wasClipped = !lockRow && typeof row.content === 'string' && summary !== row.content;
    const rawBytes = wasClipped ? Buffer.byteLength(JSON.stringify({ ...step, summary: row.content })) + 1 : 0;
    add(step, { rawBytes, wasClipped });
  });
  return { kind: 'agy', session_id: conv_id, ...finish(), oversized_line: stats.oversized_line, invalid_json: stats.invalid_json };
}
