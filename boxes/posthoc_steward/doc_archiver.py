"""Read planning-session evidence and validate the structure of steward notes."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from contracts.ledger_contract import SessionPointerRecord

from .snapshot import run_git

DEFAULT_SESSION_IDLE_SEC = 1800
_MAX_STEP_TEXT_BYTES = 32768
_MAX_PLAN_MD_BYTES = 49152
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


def session_artifact_dir(ptr: SessionPointerRecord) -> Path | None:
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
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
        fd = os.open(full_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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


def rewrite_note_as_archived(source: str) -> str:
    lines = source.splitlines()
    fence = ""
    for number, line in enumerate(lines):
        if match := re.match(r"^ {0,3}(`{3,}|~{3,})", line):
            run = match[1]
            if not fence:
                fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not line[match.end():].strip():
                fence = ""
            continue
        if not fence and _STATUS_LINE_RE.match(line.replace("**", "").replace("__", "")):
            lines[number] = "Status: archived"
            break
    else:
        lines.insert(1 if lines else 0, "Status: archived")
    return "\n".join(lines).rstrip() + "\n"
