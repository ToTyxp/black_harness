"""Host-side transcript dehydration, inline-prompt decision distillation, and gate-verified note archival."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

from contracts.ledger_contract import FactLedgerPort, SessionPointerRecord

from .patrol import PROMPTS_DIR, _invoke_runtime_bbx, check_codex_runtime_ready, resolve_runtime_bbx_bin
from .snapshot import git_env, materialize_commit_tree, resolve_default_branch_oid, resolve_git_toplevel, run_git
from .store import PatrolStoreError, StewardWorkspace, open_private_dir, read_json_if_exists, repo_hash_for_path, write_atomic_json

DEFAULT_SESSION_IDLE_SEC = 1800
_MAX_STEP_TEXT_BYTES = 32768
_MAX_PLAN_MD_BYTES = 49152
_MAX_PROMPT_DIGEST_BYTES = 110000
_NON_PLAN_MDS = frozenset({"walkthrough.md", "task.md"})
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_ADD_META_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.S)
_SETTINGS_RE = re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.S)
_ANSWER_LINE_RE = re.compile(r"(?m)^A\d+\s*:\s*.+$")
_SAFE_CID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

_VALID_STATES = frozenset({"proposed", "implemented", "rejected", "archived"})
_VALID_CATEGORIES = frozenset({"feature", "bug-fix", "simplification", "architecture", "process", "testing"})
_NOTE_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-[a-z0-9][a-z0-9-]{1,80}\.md$")
_STATUS_LINE_RE = re.compile(r"^\s*(?:[-*+]\s+)?Status\s*:\s*(\S.*?)\s*$", re.I)
_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*(?:\s+#+)?$")
_LIST_OR_QUOTE_RE = re.compile(r"^(?:[ \t]*(?:[-+*]|\d{1,9}[.)])\s+|\s*>\s?|\s*\|)")
_RULE_LINE_RE = re.compile(r"^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})\s*$")
_FORBIDDEN_IMPL_HEADINGS = frozenset({"Proposal", "Plan", "Acceptance criteria"})


def _safe_stat_regular(path: Path) -> os.stat_result | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _infer_artifact_dir_from_pointer(ptr: SessionPointerRecord) -> Path | None:
    if ptr.artifact_dir.strip():
        cand = Path(ptr.artifact_dir.strip()).expanduser()
        if cand.is_dir() and not cand.is_symlink():
            return cand
    if ptr.transcript_path.strip():
        tp = Path(ptr.transcript_path.strip()).expanduser()
        if len(tp.parts) >= 4 and tp.parts[-3:-1] == (".system_generated", "logs"):
            cand = tp.parents[2]
            if cand.is_dir() and not cand.is_symlink():
                return cand
    if ptr.conversation_id and _SAFE_CID_RE.fullmatch(ptr.conversation_id):
        cand = Path.home() / ".gemini" / "antigravity" / "brain" / ptr.conversation_id
        if cand.is_dir() and not cand.is_symlink():
            return cand
    return None


def _plan_artifact_files(artifact_dir: Path | None) -> list[Path]:
    if artifact_dir is None or artifact_dir.is_symlink() or not artifact_dir.is_dir():
        return []
    found: list[Path] = []
    try:
        with os.scandir(artifact_dir) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                lower = entry.name.lower()
                if lower.endswith(".md") and lower not in _NON_PLAN_MDS and entry.is_file(follow_symlinks=False):
                    found.append(Path(entry.path))
    except OSError:
        return []
    return found


def session_max_mtime_ns(transcript_path: Path | None, artifact_dir: Path | None) -> int:
    mtimes: list[int] = []
    if transcript_path is not None and transcript_path.name:
        for candidate in (transcript_path, transcript_path.with_name("transcript_full.jsonl")):
            st = _safe_stat_regular(candidate)
            if st is not None:
                mtimes.append(st.st_mtime_ns)
    for md_path in _plan_artifact_files(artifact_dir):
        st = _safe_stat_regular(md_path)
        if st is not None:
            mtimes.append(st.st_mtime_ns)
    return max(mtimes) if mtimes else 0


def _stream_jsonl_complete_lines(path: Path) -> list[dict[str, Any]]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return []
        with os.fdopen(fd, "rb", closefd=False) as stream:
            for raw_line in stream:
                if not raw_line.endswith(b"\n"):
                    break
                try:
                    obj = json.loads(raw_line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
    finally:
        os.close(fd)
    return records


def _hydrate_truncated_steps(transcript_path: Path, needed_indices: set[int]) -> dict[int, dict[str, Any]]:
    if not needed_indices:
        return {}
    full_path = transcript_path.with_name("transcript_full.jsonl")
    try:
        fd = os.open(full_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return {}
    hydrated: dict[int, dict[str, Any]] = {}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        with os.fdopen(fd, "rb", closefd=False) as stream:
            for raw_line in stream:
                if not raw_line.endswith(b"\n"):
                    break
                try:
                    obj = json.loads(raw_line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(obj, dict):
                    continue
                idx = obj.get("step_index")
                if type(idx) is int and idx in needed_indices:
                    hydrated[idx] = obj
                    if len(hydrated) == len(needed_indices):
                        break
    finally:
        os.close(fd)
    return hydrated


def _clean_user_input(raw: str) -> str:
    m = _USER_REQ_RE.search(raw)
    if m:
        text = m.group(1)
    else:
        text = _SETTINGS_RE.sub("", _ADD_META_RE.sub("", raw))
    text = text.strip()
    if len(text.encode("utf-8")) > _MAX_STEP_TEXT_BYTES:
        text = text.encode("utf-8")[:_MAX_STEP_TEXT_BYTES].decode("utf-8", errors="ignore") + "\n...[truncated]"
    return text


def _has_ask_question_tool(tool_calls: Any) -> bool:
    return isinstance(tool_calls, list) and any(
        isinstance(tc, dict) and tc.get("name") == "ask_question" for tc in tool_calls
    )


def _extract_questions_from_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []
    questions: list[dict[str, Any]] = []
    for tc in tool_calls:
        if not isinstance(tc, dict) or tc.get("name") != "ask_question":
            continue
        args = tc.get("args")
        if not isinstance(args, dict):
            continue
        raw_q = args.get("questions")
        parsed_q: Any = raw_q
        if isinstance(raw_q, str):
            try:
                parsed_q = json.loads(raw_q)
            except ValueError:
                parsed_q = None
        if isinstance(parsed_q, list):
            for q in parsed_q:
                if isinstance(q, dict) and isinstance(q.get("question"), str):
                    opts = [str(o) for o in (q.get("options") or ()) if isinstance(o, str)]
                    questions.append({"question": q["question"], "options": opts})
    return questions


def _correlated_commits(repo: Path, start_iso: str, end_iso: str) -> list[str]:
    if not start_iso:
        return []
    try:
        t0 = datetime.fromisoformat(start_iso.replace("Z", "+00:00")) - timedelta(minutes=5)
        t1 = (
            datetime.fromisoformat(end_iso.replace("Z", "+00:00")) + timedelta(hours=4)
            if end_iso
            else datetime.now(timezone.utc)
        )
        out = run_git(
            repo,
            "log",
            "--all",
            f"--since={t0.isoformat()}",
            f"--until={t1.isoformat()}",
            "--oneline",
            "-n",
            "20",
        )
        return [line.strip() for line in out.decode("utf-8", errors="replace").splitlines() if line.strip()]
    except Exception:
        return []


def dehydrate_session(
    repo: Path,
    conversation_id: str,
    transcript_path: Path,
    artifact_dir: Path | None,
) -> tuple[str, str]:
    """Return (first_date_yyyy_mm_dd, clean_markdown_digest) from host transcript and plan artifacts."""
    raw_steps = _stream_jsonl_complete_lines(transcript_path)
    candidate_indices: set[int] = set()
    awaiting_answer = False
    selected: list[dict[str, Any]] = []

    for rec in raw_steps:
        rtype = rec.get("type")
        idx = rec.get("step_index")
        if rtype == "USER_INPUT":
            content = str(rec.get("content") or "")
            if content.startswith("<SYSTEM_MESSAGE>"):
                continue
            selected.append(rec)
            if rec.get("truncated_fields") and type(idx) is int:
                candidate_indices.add(idx)
            awaiting_answer = False
        elif rtype == "PLANNER_RESPONSE":
            has_ask = _has_ask_question_tool(rec.get("tool_calls"))
            has_text = bool(str(rec.get("content") or "").strip())
            has_other_tools = bool(rec.get("tool_calls")) and not has_ask
            if has_ask or (has_text and not has_other_tools):
                selected.append(rec)
                if rec.get("truncated_fields") and type(idx) is int:
                    candidate_indices.add(idx)
            awaiting_answer = has_ask
        elif rtype == "GENERIC" and awaiting_answer:
            content = str(rec.get("content") or "")
            is_truncated = bool(rec.get("truncated_fields"))
            if _ANSWER_LINE_RE.search(content) or is_truncated:
                selected.append(rec)
                if is_truncated and type(idx) is int:
                    candidate_indices.add(idx)
                awaiting_answer = False

    hydrated = _hydrate_truncated_steps(transcript_path, candidate_indices)
    timestamps = [str(r.get("created_at") or "") for r in raw_steps if isinstance(r.get("created_at"), str) and r.get("created_at")]
    first_ts = timestamps[0] if timestamps else datetime.now(timezone.utc).isoformat()
    last_ts = timestamps[-1] if timestamps else first_ts
    first_date = first_ts[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", first_ts) else datetime.now(timezone.utc).date().isoformat()

    sections: list[str] = [
        f"# Planning Session Digest ({conversation_id})",
        "",
        f"- Repository: `{repo.name}`",
        f"- Window: `{first_ts}` -> `{last_ts}`",
        "",
        "## Interview & User Decisions",
        "",
    ]

    for rec in selected:
        idx = rec.get("step_index")
        full = hydrated.get(idx, rec) if type(idx) is int else rec
        rtype = full.get("type")
        if rtype == "USER_INPUT":
            cleaned = _clean_user_input(str(full.get("content") or ""))
            if cleaned:
                sections.extend([f"### User Request (step {idx})", "", cleaned, ""])
        elif rtype == "PLANNER_RESPONSE":
            qs = _extract_questions_from_tool_calls(full.get("tool_calls"))
            if qs:
                for q_idx, q in enumerate(qs, start=1):
                    sections.append(f"**Q{q_idx}**: {q['question']}")
                    for opt in q["options"]:
                        sections.append(f"- {opt}")
                    sections.append("")
            elif str(full.get("content") or "").strip():
                msg = str(full.get("content")).strip()
                if len(msg) <= 4000:
                    sections.extend([f"**Architect Summary**:\n{msg}", ""])
        elif rtype == "GENERIC":
            ans = "\n".join(_ANSWER_LINE_RE.findall(str(full.get("content") or "")))
            if ans:
                sections.extend([f"**User Decision**:\n{ans}", ""])

    plan_files = _plan_artifact_files(artifact_dir)
    if plan_files:
        sections.extend(["## Plan Artifacts", ""])
        remaining = _MAX_PLAN_MD_BYTES
        for pf in plan_files:
            if remaining <= 0:
                break
            try:
                raw_md = pf.read_bytes()[:remaining].decode("utf-8", errors="ignore").strip()
            except OSError:
                continue
            remaining -= len(raw_md.encode("utf-8"))
            sections.extend([f"### Artifact: {pf.name}", "", raw_md, ""])

    commits = _correlated_commits(repo, first_ts, last_ts)
    if commits:
        sections.extend(["## Correlated Repository Commits", ""])
        sections.extend(f"- `{c}`" for c in commits)
        sections.append("")

    return first_date, "\n".join(sections).strip() + "\n"


def validate_note_draft(rel_path: str, source: str) -> list[str]:
    """Zero-dependency structural validator (~40 lines) compatible with any 0-day repository."""
    errors: list[str] = []
    prefix = ".agents/notes/"
    if not rel_path.startswith(prefix):
        return ["note path must start with .agents/notes/"]
    parts = rel_path.removeprefix(prefix).split("/")
    if len(parts) != 3 or parts[0] not in _VALID_STATES or parts[1] not in _VALID_CATEGORIES:
        return ["note path must match .agents/notes/<state>/<category>/yyyy-mm-dd-<slug>.md"]
    state, _, fname = parts
    m = _NOTE_NAME_RE.match(fname)
    if not m:
        errors.append("note filename must match yyyy-mm-dd-<slug>.md")
    else:
        try:
            date.fromisoformat(m.group(1))
        except ValueError:
            errors.append("invalid ISO date in note filename")

    lines = source.splitlines()
    statuses: list[str] = []
    h2_titles: set[str] = set()
    in_fence = False
    prev_prose = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            prev_prose = False
            continue
        if in_fence:
            continue
        sm = _STATUS_LINE_RE.match(line.replace("**", "").replace("__", ""))
        if sm and not line.lstrip().startswith(">"):
            statuses.append(sm.group(1).strip().casefold())
            prev_prose = False
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            if len(hm.group(1)) == 2:
                h2_titles.add(hm.group(2).strip())
            prev_prose = False
            continue
        if not stripped or _LIST_OR_QUOTE_RE.match(line) or _RULE_LINE_RE.match(line) or line.startswith(("    ", "\t")) or stripped.startswith("<!--"):
            prev_prose = False
            continue
        if prev_prose:
            errors.append("prose paragraph spans multiple physical lines; join each paragraph onto one line")
            break
        prev_prose = True

    if len(statuses) != 1 or statuses[0] != state:
        errors.append(f"note must contain exactly one 'Status: {state}' line")
    if "Alternatives considered" not in h2_titles:
        errors.append("note is missing '## Alternatives considered'")
    if state == "implemented":
        if "Decision" not in h2_titles:
            errors.append("implemented note is missing '## Decision'")
        bad = h2_titles.intersection(_FORBIDDEN_IMPL_HEADINGS)
        if bad:
            errors.append(f"implemented note retains draft section(s): {sorted(bad)}")
    return errors


def rewrite_note_as_archived(source: str, archive_note: str = "") -> str:
    out_lines: list[str] = []
    replaced = False
    inserted_note = False
    for line in source.splitlines():
        if not replaced and _STATUS_LINE_RE.match(line.replace("**", "").replace("__", "")):
            out_lines.append("Status: archived")
            replaced = True
            if archive_note.strip():
                clean_reason = " ".join(archive_note.strip().splitlines())
                out_lines.extend(["", f"归档说明：{clean_reason}"])
                inserted_note = True
            continue
        out_lines.append(line)
    if not replaced:
        out_lines.insert(1 if out_lines else 0, "Status: archived")
        if archive_note.strip() and not inserted_note:
            out_lines.insert(2, f"归档说明：{' '.join(archive_note.strip().splitlines())}")
    return "\n".join(out_lines).rstrip() + "\n"


def _verify_with_repo_doc_gate_if_present(
    source_tree: Path,
    new_files: dict[str, str],
    moves: list[tuple[str, str, str]],
) -> tuple[bool, str]:
    gate_script = source_tree / "scripts" / "checks" / "check_docs_and_notes.py"
    if not gate_script.is_file():
        return True, ""
    with TemporaryDirectory(prefix="bbx-note-gate-") as tmp_str:
        overlay = Path(tmp_str).resolve() / "tree"
        shutil.copytree(
            source_tree,
            overlay,
            symlinks=True,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", ".venv", ".task-tmp"),
        )
        for src_rel, dst_rel, archived_content in moves:
            src_p = overlay / src_rel
            dst_p = overlay / dst_rel
            if src_p.is_file():
                src_p.unlink()
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            dst_p.write_text(archived_content, encoding="utf-8")
        for rel_p, content in new_files.items():
            target_p = overlay / rel_p
            target_p.parent.mkdir(parents=True, exist_ok=True)
            target_p.write_text(content, encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", str(overlay / "scripts/checks/check_docs_and_notes.py"), "--root", str(overlay), "--mode", "fast"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return False, (proc.stdout or proc.stderr).strip()
    return True, ""


def _existing_notes_inventory(tree_root: Path) -> list[str]:
    notes_dir = tree_root / ".agents" / "notes"
    if not notes_dir.is_dir():
        return []
    return sorted(
        p.relative_to(tree_root).as_posix()
        for p in notes_dir.rglob("*.md")
        if p.is_file() and p.name != "README.md"
    )


def _distill_via_codex(
    bbx_bin: Path,
    snapshot_dir: Path,
    digest_markdown: str,
) -> dict[str, Any]:
    existing = _existing_notes_inventory(snapshot_dir)
    trimmed = digest_markdown.encode("utf-8")[:_MAX_PROMPT_DIGEST_BYTES].decode("utf-8", errors="ignore")
    payload = {
        "existing_notes": existing,
        "session_digest": trimmed,
    }
    with TemporaryDirectory(prefix="bbx-doc-distill-") as scratch_str:
        scratch = Path(scratch_str)
        prompt_p = scratch / "distill-input.json"
        out_p = scratch / "distill-output.json"
        prompt_p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        proc = _invoke_runtime_bbx(
            bbx_bin,
            "exec",
            str(snapshot_dir),
            "--sandbox",
            "readonly",
            "--instructions",
            str(PROMPTS_DIR / "DOC_DISTILL_PROMPT.md"),
            "--prompt",
            str(prompt_p),
            "--out",
            str(out_p),
            timeout=600,
        )
        if proc.returncode != 0 or not out_p.is_file():
            raise PatrolStoreError(f"doc distillation exec failed: {(proc.stderr or proc.stdout).strip()[:300]}")
        data = json.loads(out_p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise PatrolStoreError("doc distillation must return a JSON object")
        return data


def process_repo_sessions(
    steward: StewardWorkspace,
    ledger: FactLedgerPort,
    repo: Path,
    *,
    snapshot_dir: Path | None = None,
    no_llm: bool = False,
    flush_sessions: bool = False,
    idle_sec: int = DEFAULT_SESSION_IDLE_SEC,
    bbx_bin: Path | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Dehydrate settled /grill-me & /plan sessions for `repo` and stage gate-verified .agents/notes/ drafts."""
    canon_repo = resolve_git_toplevel(repo)
    r_hash = repo_hash_for_path(canon_repo)
    now_ts = time.time() if now_epoch is None else now_epoch

    with open_private_dir(steward.root, create=True) as root_fd:
        with open_private_dir(r_hash, dir_fd=root_fd, create=True) as repo_fd:
            with open_private_dir("archive", dir_fd=repo_fd, create=True) as arch_fd:
                state = read_json_if_exists(arch_fd, "watermarks.json", {"cursor": "", "sessions": {}})
                cursor = str(state.get("cursor") or "")
                sessions_map: dict[str, dict[str, Any]] = dict(state.get("sessions") or {})

    def _merge_ptr(prev: SessionPointerRecord | None, nxt: SessionPointerRecord) -> SessionPointerRecord:
        if prev is None:
            return nxt
        return SessionPointerRecord(
            event_id=nxt.event_id or prev.event_id,
            ts=nxt.ts or prev.ts,
            repo_hash=nxt.repo_hash or prev.repo_hash,
            action=nxt.action or prev.action,
            workspace=nxt.workspace or prev.workspace,
            repo=nxt.repo or prev.repo,
            conversation_id=nxt.conversation_id,
            transcript_path=nxt.transcript_path.strip() or prev.transcript_path.strip(),
            artifact_dir=nxt.artifact_dir.strip() or prev.artifact_dir.strip(),
        )

    # Pull all new session pointers for this repo_hash
    discovered: dict[str, SessionPointerRecord] = {}
    while True:
        batch, next_cur = ledger.read_local_session_pointers(repo_hash=r_hash, since_cursor=cursor, limit=200)
        for ptr in batch:
            discovered[ptr.conversation_id] = _merge_ptr(discovered.get(ptr.conversation_id), ptr)
        if next_cur == cursor or not batch:
            cursor = next_cur
            break
        cursor = next_cur

    # Merge previously discovered sessions so partial merge_main pointers never clobber valid paths
    for cid, meta in sessions_map.items():
        if not isinstance(meta, dict):
            continue
        hist_ptr = SessionPointerRecord(
            event_id="",
            ts="",
            repo_hash=r_hash,
            action="stop_check",
            workspace=str(canon_repo),
            repo=str(canon_repo),
            conversation_id=cid,
            transcript_path=str(meta.get("transcript_path") or ""),
            artifact_dir=str(meta.get("artifact_dir") or ""),
        )
        discovered[cid] = _merge_ptr(hist_ptr, discovered[cid]) if cid in discovered else hist_ptr

    runtime = bbx_bin or resolve_runtime_bbx_bin()
    llm_ok = False
    if not no_llm and discovered:
        llm_ok, _ = check_codex_runtime_ready(runtime)

    dehydrated_count = 0
    staged_files_added: list[str] = []
    distill_errors: list[str] = []
    skipped_active = 0

    arch_dir = steward.repo_dir(r_hash) / "archive"
    sess_dir = arch_dir / "sessions"
    staged_dir = arch_dir / "staged_notes"
    sess_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    owned_temp: TemporaryDirectory[str] | None = None
    try:
        for cid, ptr in sorted(discovered.items()):
            raw_tp = ptr.transcript_path.strip()
            t_path = Path(raw_tp).expanduser() if raw_tp else None
            if t_path is None or not t_path.name:
                continue
            art_dir = _infer_artifact_dir_from_pointer(ptr)
            max_ns = session_max_mtime_ns(t_path, art_dir)
            if max_ns == 0:
                continue
            prev_meta = sessions_map.get(cid, {})
            prev_ns = int(prev_meta.get("max_mtime_ns") or 0)
            prev_status = str(prev_meta.get("status") or "")

            needs_dehydrate = max_ns > prev_ns
            needs_llm = (not no_llm and llm_ok) and (needs_dehydrate or prev_status == "dehydrated_pending_llm")
            if not needs_dehydrate and not needs_llm:
                continue

            if not flush_sessions and (now_ts - (max_ns / 1_000_000_000.0)) < idle_sec:
                if cid not in sessions_map:
                    sessions_map[cid] = {
                        "transcript_path": str(t_path),
                        "artifact_dir": str(art_dir) if art_dir else "",
                        "max_mtime_ns": 0,
                        "digest_name": "",
                        "status": "active_deferred",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                skipped_active += 1
                continue

            first_date, digest_md = dehydrate_session(canon_repo, cid, t_path, art_dir)
            digest_name = str(prev_meta.get("digest_name") or f"{first_date}-{cid[:8]}.md")
            digest_path = sess_dir / digest_name
            digest_path.write_text(digest_md, encoding="utf-8")
            os.chmod(digest_path, 0o600)
            dehydrated_count += 1

            status_tag = "dehydrated_pending_llm"
            if not no_llm and llm_ok:
                try:
                    if snapshot_dir is None:
                        owned_temp = TemporaryDirectory(prefix="bbx-arch-snap-")
                        _, oid = resolve_default_branch_oid(canon_repo)
                        snapshot_dir = Path(owned_temp.name) / "tree"
                        materialize_commit_tree(canon_repo, oid, snapshot_dir, init_git=True)
                    distilled = _distill_via_codex(runtime, snapshot_dir, digest_md)
                    if distilled.get("outcome") == "skip_routine":
                        status_tag = "skipped_routine"
                    elif distilled.get("outcome") == "stage_notes":
                        staged = _validate_and_stage_distilled(canon_repo, snapshot_dir, staged_dir, distilled)
                        staged_files_added.extend(staged)
                        status_tag = "staged" if staged else "rejected_invalid_draft"
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    status_tag = "dehydrated_pending_llm"
                    distill_errors.append(f"{cid[:8]}: {str(exc)[:180]}")

            sessions_map[cid] = {
                "transcript_path": str(t_path),
                "artifact_dir": str(art_dir) if art_dir else "",
                "max_mtime_ns": max_ns,
                "digest_name": digest_name,
                "status": status_tag,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
    finally:
        if owned_temp is not None:
            owned_temp.cleanup()

    with open_private_dir(steward.root, create=True) as root_fd:
        with open_private_dir(r_hash, dir_fd=root_fd, create=True) as repo_fd:
            with open_private_dir("archive", dir_fd=repo_fd, create=True) as arch_fd:
                write_atomic_json(arch_fd, "watermarks.json", {"cursor": cursor, "sessions": sessions_map})

    return {
        "dehydrated_sessions": dehydrated_count,
        "staged_notes": staged_files_added,
        "distill_errors": distill_errors,
        "skipped_active_sessions": skipped_active,
        "pending_staged_count": count_staged_notes(staged_dir),
    }


def _validate_and_stage_distilled(
    canon_repo: Path,
    snapshot_dir: Path,
    staged_dir: Path,
    distilled: dict[str, Any],
) -> list[str]:
    candidate_new: dict[str, str] = {}
    for item in distilled.get("new_notes") or ():
        if not isinstance(item, dict):
            continue
        state = str(item.get("state") or "").strip()
        cat = str(item.get("category") or "").strip()
        fname = str(item.get("filename") or "").strip()
        content = str(item.get("content") or "").rstrip() + "\n"
        if state not in {"implemented", "rejected"}:
            continue
        rel = f".agents/notes/{state}/{cat}/{fname}"
        if validate_note_draft(rel, content):
            continue
        candidate_new[rel] = content

    candidate_moves: list[tuple[str, str, str]] = []
    for mv in distilled.get("archive_moves") or ():
        if not isinstance(mv, dict):
            continue
        src_rel = str(mv.get("source_rel_path") or "").strip()
        note_reason = str(mv.get("archive_note") or "").strip()
        if not src_rel.startswith(".agents/notes/"):
            continue
        parts = src_rel.removeprefix(".agents/notes/").split("/")
        if len(parts) != 3 or parts[0] not in {"proposed", "implemented"} or parts[1] not in _VALID_CATEGORIES:
            continue
        dst_rel = f".agents/notes/archived/{parts[1]}/{parts[2]}"
        # Never overwrite an already archived file (immutable history invariant)
        if (snapshot_dir / dst_rel).exists() or (canon_repo / dst_rel).exists():
            continue
        src_file = snapshot_dir / src_rel
        if not src_file.is_file():
            continue
        rewritten = rewrite_note_as_archived(src_file.read_text(encoding="utf-8"), note_reason)
        if validate_note_draft(dst_rel, rewritten):
            continue
        candidate_moves.append((src_rel, dst_rel, rewritten))

    if not candidate_new and not candidate_moves:
        return []

    ok, _ = _verify_with_repo_doc_gate_if_present(snapshot_dir, candidate_new, candidate_moves)
    if not ok:
        return []

    staged_paths: list[str] = []
    for rel, content in candidate_new.items():
        dest = staged_dir / rel
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        os.chmod(dest, 0o600)
        staged_paths.append(rel)

    moves_file = staged_dir / "moves.json"
    existing_moves: list[dict[str, str]] = []
    if moves_file.is_file():
        try:
            existing_moves = json.loads(moves_file.read_text(encoding="utf-8"))
        except ValueError:
            existing_moves = []
    known_srcs = {m.get("source_rel_path") for m in existing_moves if isinstance(m, dict)}
    for src_rel, dst_rel, rewritten in candidate_moves:
        if src_rel not in known_srcs:
            existing_moves.append({"source_rel_path": src_rel, "dest_rel_path": dst_rel, "content": rewritten})
            staged_paths.append(f"{src_rel} -> {dst_rel}")
    if existing_moves:
        moves_file.write_text(json.dumps(existing_moves, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(moves_file, 0o600)
    return staged_paths


def count_staged_notes(staged_dir: Path) -> int:
    if not staged_dir.is_dir():
        return 0
    files_cnt = sum(1 for p in (staged_dir / ".agents/notes").rglob("*.md") if p.is_file()) if (staged_dir / ".agents/notes").is_dir() else 0
    moves_cnt = 0
    moves_p = staged_dir / "moves.json"
    if moves_p.is_file():
        try:
            moves_cnt = len(json.loads(moves_p.read_text(encoding="utf-8")))
        except Exception:
            moves_cnt = 0
    return files_cnt + moves_cnt


def apply_staged_notes(steward: StewardWorkspace, repo: Path) -> dict[str, Any]:
    """Transactionally land staged .agents/notes/ files & archive moves into target repo, rolling back on gate error."""
    canon_repo = resolve_git_toplevel(repo)
    r_hash = repo_hash_for_path(canon_repo)
    staged_dir = steward.repo_dir(r_hash) / "archive" / "staged_notes"
    if not staged_dir.is_dir() or count_staged_notes(staged_dir) == 0:
        return {"applied_files": [], "applied_moves": []}

    dirty = run_git(canon_repo, "status", "--porcelain", "--", ".agents/notes").decode("utf-8", errors="replace").strip()
    if dirty:
        raise PatrolStoreError("Target repository has uncommitted changes under .agents/notes/; commit or stash first")

    new_files: dict[str, str] = {}
    notes_root = staged_dir / ".agents" / "notes"
    if notes_root.is_dir():
        for fpath in sorted(notes_root.rglob("*.md")):
            rel = fpath.relative_to(staged_dir).as_posix()
            new_files[rel] = fpath.read_text(encoding="utf-8")

    moves_file = staged_dir / "moves.json"
    moves: list[dict[str, str]] = []
    if moves_file.is_file():
        moves = json.loads(moves_file.read_text(encoding="utf-8"))

    backups: dict[Path, bytes | None] = {}

    def _record_backup(p: Path) -> None:
        if p not in backups:
            backups[p] = p.read_bytes() if p.is_file() else None

    try:
        applied_moves: list[str] = []
        for mv in moves:
            src_p = canon_repo / mv["source_rel_path"]
            dst_p = canon_repo / mv["dest_rel_path"]
            if dst_p.exists():
                raise PatrolStoreError(f"Refusing to overwrite immutable archived note: {mv['dest_rel_path']}")
            if not src_p.is_file():
                continue
            _record_backup(src_p)
            _record_backup(dst_p)
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            dst_p.write_text(mv["content"], encoding="utf-8")
            src_p.unlink()
            applied_moves.append(f"{mv['source_rel_path']} -> {mv['dest_rel_path']}")

        applied_files: list[str] = []
        for rel, content in new_files.items():
            dst_p = canon_repo / rel
            if rel.startswith(".agents/notes/archived/") and dst_p.exists():
                raise PatrolStoreError(f"Refusing to overwrite immutable archived note: {rel}")
            _record_backup(dst_p)
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            dst_p.write_text(content, encoding="utf-8")
            applied_files.append(rel)

        gate_script = canon_repo / "scripts" / "checks" / "check_docs_and_notes.py"
        if gate_script.is_file():
            proc = subprocess.run(
                [sys.executable, "-B", str(gate_script), "--root", str(canon_repo), "--mode", "fast"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                env=git_env(),
            )
            if proc.returncode != 0:
                raise PatrolStoreError(f"Document gate rejected staged notes: {(proc.stdout or proc.stderr).strip()}")
    except Exception:
        for path, old_bytes in backups.items():
            if old_bytes is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(old_bytes)
        raise

    shutil.rmtree(staged_dir, ignore_errors=True)
    staged_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return {"applied_files": applied_files, "applied_moves": applied_moves}
