"""Plan and apply a human-approved document-only bootstrap. No project code is imported."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
import difflib
import errno
import fcntl
import hashlib
import json
import os
import posixpath
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import subprocess
import sys


RECEIPT = "bbx/docs-init.json"
RULE_NAMES = {"AGENTS.md", "CLAUDE.md", "GEMINI.md"}
RULE_SETTINGS = {"repo-layout.json", "doc-budgets.json"}
SCHEMA_VERSION = 1
MAX_DOCUMENT_BYTES = 256 * 1024
MAX_METADATA_BYTES = 2 * 1024 * 1024
REMEMBERED = {"read_only", "routes", "roles", "write_enabled", "personal", "skill_path", "templates"}
LOCAL = {"TODO.md": "todo", "IDEAS.md": "idea", "LEARNINGS.md": "learning"}
SKILL_ROOTS = (".agents/skills", ".agent/skills", "skills", ".codex/skills", "docs/skills")
SKILL_SUFFIX = "use-project-docs/SKILL.md"
SKIP = {".git", ".venv", "node_modules", "vendor", "dist", "build", "__pycache__", ".steward-issues"}
FROZEN = {"archived", "archive", "frozen", "generated", ".archive"}
NON_DOC_CONTENT = {"test", "tests", "fixtures", "prompts", "templates", "node_modules"}
TIER = {
    "architecture": "architecture", "design": "design", "subsystems": "subsystem",
    "postmortem": "postmortem", "postmortems": "postmortem", "cookbook": "cookbook",
    "user": "user_guide", "core-guidelines": "core_guideline", "defensive-patterns": "defensive_pattern",
    "development": "development", "persistence-changes": "persistence_history",
}
CUSTOM_ROLES = set(TIER.values()) | {"readme", "package_readme", "reference", "standing_rule"}
PROTECTED = re.compile(r"<!--[^>]*(?:generated|自动生成|read.only)|do not edit|勿手工修改|禁止手工修改", re.I)
NO_FEEDBACK = re.compile(r"(?:不允许|严禁|禁止|不得|永不|不接受|不自动|不(?=回[写灌])|禁(?=回[写灌]))[^。\n]{0,32}(?:回灌|回写|自动写入)|"
                         r"(?:no|never|do not|must not)[ -](?:write[ -]?back|backfill|write to (?:the )?repo)", re.I)
BAN_SCOPE = re.compile(r"仓库|本仓|原仓|目标仓|工作树|文档|治理平台|repo[- ]steward|hermes|"
                       r"\brepo(?:sitory)?\b|\bworktree\b|\bdocs?\b|\bdocument(?:ation|s)?\b", re.I)
STANDALONE = re.compile(r"(?:不允许|严禁|禁止|不得|永不|不接受|不|禁)(?:自动)?(?:回灌|回写|写入)|"
                        r"(?:no|never|do not|must not)[ -](?:write[ -]?back|backfill)", re.I)
CLAUSE = re.compile(r"[。！？；;?!\n|，,]|\.(?=\s|$)")
PROTECTED_PATH = re.compile(r"(?:^|/)(?:assets?|materials?|corpus|素材|材料)(?:[-_./]|$)|"
                            r"(?:^|[-_./])(?:contracts?|protocols?|schemas?)(?:[-_./]|$)|合同|协议", re.I)
PROTECTED_RULE = re.compile(r"受保护|代码合同|(?:禁止|严禁|不得|不可|不允许)(?:修改|改动?|覆盖|编辑)|只读|read[- ]only|protected", re.I)
BARE_GUIDE = re.compile(r"(?<![a-zA-Z0-9_./-])((?:AGENTS|CLAUDE|GEMINI)\.md)(?![a-zA-Z0-9_./-])")
MD_PATH = re.compile(r"`([^`\n]+\.md)`|\[[^\]\n]*\]\(([^)\n]+\.md)(?:#[^)\n]*)?\)", re.I)
TASKS = {
    "feature": ("开始新功能", ("design", "readme", "subsystem", "architecture", "agent_note")),
    "contract": ("改架构或接口", ("architecture", "subsystem", "design", "persistence_history", "agent_note")),
    "incident": ("调试故障", ("postmortem", "defensive_pattern", "subsystem", "architecture")),
    "alternative": ("提出替代方案", ("agent_note", "design", "architecture")),
    "process": ("调整开发流程", ("standing_rule", "development", "core_guideline", "cookbook", "skill")),
    "docs": ("修改文档", ("standing_rule", "readme", "reference", "user_guide", "package_readme")),
}
DIR_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


class Error(Exception):
    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


def require(ok, message: str, code: str = "INVALID_INIT"):
    if not ok:
        raise Error(code, message)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(value) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode()


def relative(name: str) -> str:
    require(isinstance(name, str) and name and not name.startswith("/")
            and not re.search(r"[\\:\x00-\x1f\x7f`|]", name)
            and not any(p.lower() in {"", ".", "..", *SKIP} for p in name.split("/")),
            f"不支持的相对路径 {name!r}", "INVALID_PATH")
    return name


def git(repo: Path, *args: str, allow_missing=False) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
        env=env, capture_output=True, stdin=subprocess.DEVNULL,
    )
    if allow_missing and result.returncode == 1:
        return b""
    require(result.returncode == 0, f"Git 无法验证 {args[0]}", "GIT_ERROR")
    return result.stdout


def identity(repo: Path) -> tuple[Path, str]:
    primary = git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0", 1)[0]
    require(primary == b"worktree " + os.fsencode(repo), "请在主工作树根目录运行", "NOT_PRIMARY")
    ref = git(repo, "symbolic-ref", "-q", "HEAD", allow_missing=True)
    require(ref.strip() == b"refs/heads/main", "主工作树没有检出 main", "NOT_MAIN")
    common = Path(os.fsdecode(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
                              .removesuffix(b"\n"))).resolve(strict=True)
    oid = git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", allow_missing=True).decode().strip()
    if not oid:
        require(not git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/main"),
                "无法读取 main 提交", "GIT_ERROR")
    return common, oid


@contextmanager
def parent_directory(root: Path, name: str, created=None):
    """Traverse relative to stable descriptors without following a component symlink."""
    fd = os.open(root, DIR_FLAGS)
    try:
        for part in relative(name).split("/")[:-1]:
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if created is None:
                    raise
                os.mkdir(part, 0o755, dir_fd=fd)
                created.append((os.dup(fd), part))
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, name.rsplit("/", 1)[-1]
    finally:
        os.close(fd)


@dataclass(frozen=True)
class File:
    data: bytes
    mode: int

    def text(self):
        return self.data.decode("utf-8-sig")


def read_at(folder: int, leaf: str, limit=MAX_METADATA_BYTES) -> File | None:
    try:
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"拒绝特殊文件或硬链接 {leaf}", "UNSAFE_FILE")
        data = stream.read(limit + 1)
        require(len(data) <= limit, f"文件超出读取预算 {leaf}", "FILE_TOO_LARGE")
        return File(data, stat.S_IMODE(info.st_mode))


def read(root: Path, name: str, limit=MAX_METADATA_BYTES) -> File | None:
    try:
        with parent_directory(root, name) as (folder, leaf):
            return read_at(folder, leaf, limit)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise Error("UNSAFE_FILE", f"禁止穿越链接或非目录 {name}") from exc
        raise


def json_file(source: File | None) -> dict:
    if source is None:
        return {}
    parsed = json.loads(source.text())
    require(isinstance(parsed, dict), "配置需要 JSON 对象")
    return parsed


def is_frozen(name: str) -> bool:
    return bool(FROZEN.intersection(name.lower().split("/")))


def category(name: str) -> str:
    path = PurePosixPath(name)
    if name in LOCAL:
        return LOCAL[name]
    if path.name in RULE_NAMES or name.startswith(".agents/rules/"):
        return "standing_rule"
    if path.name == "SKILL.md":
        return "skill"
    if name.startswith(".agents/notes/"):
        return "agent_note"
    if name.startswith(("docs/", "doc/")):
        tier = path.parts[1].removesuffix(".md").removesuffix(".zh")
        if tier in TIER:
            return TIER[tier]
    if path.name.startswith("README."):
        return "readme" if len(path.parts) == 1 else "package_readme"
    if path.stem.lower() in {"architecture", "architecture.zh"}:
        return "architecture"
    return "reference"


def protected_document(name: str, role: str, data: bytes) -> bool:
    return (role in {"standing_rule", "skill", "agent_note", "postmortem"} or is_frozen(name)
            or name.startswith(".") or "skills" in name.split("/") or bool(PROTECTED_PATH.search(name))
            or bool(NON_DOC_CONTENT.intersection(name.lower().split("/")))
            or bool(PROTECTED.search(data.decode("utf-8-sig"))))


def editable_doc(name: str, role: str, custom: dict) -> bool:
    """Require a recognized documentation root or an explicitly reviewed custom responsibility."""
    return (role != "standing_rule" and ("/" not in name or name in custom
            or role in {"package_readme", "architecture"}
            or name.startswith(("docs/", "doc/", "references/", "notes/", "adr/", "rfcs/"))))


def allows_layout(layout: dict, name: str) -> bool:
    top = name.split("/")[0]
    choices = ("allowed_top_dirs", "allowed_top_level_dirs") if "/" in name else (
        "allowed_top_files", "allowed_top_level_files")
    return all(top in layout[key] for key in choices if key in layout) and not any(
        name == bad or name.startswith(bad.rstrip("/") + "/") for bad in layout.get("forbidden_tracked_paths", [])
    )


def skill_location(known: set[str], layout: dict, preferred: str = "") -> str:
    options = [root + "/" + SKILL_SUFFIX for root in SKILL_ROOTS]
    existing = [path for path in options if path in known]
    require(len(existing) < 2, "多个 use-project-docs 入口，先选定唯一归属")
    if preferred:
        require(preferred in options and (not existing or preferred in existing), "工作区技能目录与已有入口不符")
        options = [preferred]
    elif existing:
        options = existing
    else:
        options.sort(key=lambda option: not any(
            p.startswith(option.removesuffix(SKILL_SUFFIX)) and p.endswith("/SKILL.md") for p in known))
    for option in options:
        if allows_layout(layout, option):
            return option
    raise Error("LAYOUT_CONFLICT", "现有目录约定未提供可存放技能的位置")


def check_budget(name: str, body: str, budgets: dict):
    limits = budgets.get("documents", budgets).get(name, {})
    require(len(body.encode()) <= MAX_DOCUMENT_BYTES and len(body.splitlines()) <= limits.get("max_lines", float("inf"))
            and len(body.split()) <= limits.get("max_words", float("inf")),
            f"文档超出预算 {name}", "DOCUMENT_BUDGET")


def note_directory(name: str) -> bool:
    parts = name.split("/")
    return (len(parts) == 4 and parts[:2] == [".agents", "notes"]
            and parts[2] in {"proposed", "implemented", "rejected"} and not is_frozen(name))


def template_source(directory: str, source: str, texts: dict[str, str]) -> str:
    require(source in texts and not is_frozen(source), f"模板来源无效 {source}")
    role = category(source)
    text = texts[source]
    parent = str(PurePosixPath(source).parent)
    if PurePosixPath(source).name == "README.md":
        fenced = re.findall(r"(?ms)^```(?:markdown|md)\s*\n(.+?)^```\s*$", text)
        require(len(fenced) == 1 and (parent == directory or directory.startswith(parent + "/")),
                f"需要同类唯一 Markdown 模板 {source}")
        text = fenced[0]
    else:
        require(parent == directory, "范例必须来自同一目录")
    if note_directory(directory):
        require(role == "agent_note" and "## Alternatives considered" in text
                and "## " + ("Decision" if "/implemented/" in directory else "Proposal") in text,
                "需完整的同类决策范例")
        return role
    require(role == "postmortem" and directory in {"docs/postmortem", "docs/postmortems", "doc/postmortem"}
            and "## Guardrails" in text, "仅支持含防复发措施的复盘样例")
    return role


def read_only(name: str, blocked: set[str]) -> bool:
    return any(name == b or name.startswith(b + "/") for b in blocked)


def has_current_ban(name: str, content: str, *, standing=False) -> bool:
    """Local domain constraints in prose must not disable an unrelated document workflow."""
    if is_frozen(name) or category(name) in {"skill", "postmortem"}:
        return False
    if category(name) == "agent_note" and PurePosixPath(name).name != "README.md":
        return False
    if standing or category(name) == "standing_rule":
        return bool(NO_FEEDBACK.search(content))
    for clause in CLAUSE.split(content):
        plain = clause.strip(" \t#*-+>_`.:：")
        if STANDALONE.fullmatch(plain) or (NO_FEEDBACK.search(plain) and BAN_SCOPE.search(plain)):
            return True
    return False


def protected_links(texts: dict, roles: dict) -> set[str]:
    """Respect Markdown explicitly identified as protected by the owning repository."""
    paths = set()
    for name, text in texts.items():
        if roles.get(name, category(name)) != "standing_rule" or is_frozen(name):
            continue
        for clause in CLAUSE.split(text):
            if not PROTECTED_RULE.search(clause):
                continue
            targets = {code or link for code, link in MD_PATH.findall(clause)}
            targets.update(BARE_GUIDE.findall(MD_PATH.sub("", clause)))
            for target in targets:
                local = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                if local in texts:
                    paths.add(local)
                elif target in texts:
                    paths.add(target)
    return paths


def report_conflicts(plan, texts: dict[str, str]) -> None:
    identical = {}
    for name, body in sorted(texts.items()):
        if not is_frozen(name) and body.strip():
            identical.setdefault(digest(body.strip().encode()), []).append(name)
    for names in identical.values():
        if len(names) > 1:
            plan.questions.append("发现相同正文，请核对唯一归属 " + "、".join(names))


def templates(texts: dict[str, str], blocked: set[str], spec: dict, questions: list[str]) -> list[dict]:
    examples: dict[str, list[str]] = {}
    for source in sorted(texts):
        directory = str(PurePosixPath(source).parent)
        if read_only(source, blocked) or category(source) not in {"postmortem", "agent_note"}:
            continue
        try:
            template_source(directory, source, texts)
        except Error:
            continue
        examples.setdefault(directory, []).append(source)
    choices = {}
    for directory, files in examples.items():
        readme = directory + "/README.md"
        if readme in files or len(files) == 1:
            choices[directory] = readme if readme in files else files[0]
        elif "templates" not in spec:
            questions.append(f"{directory} 有多份范例，明确模板前仅供查阅")
    if "templates" in spec:
        choices = spec["templates"]
        require(isinstance(choices, dict), "templates 需要目录到模板路径的映射")
    result = []
    for directory, source in sorted(choices.items()):
        relative(source)
        relative(directory)
        require(not read_only(source, blocked) and not read_only(directory, blocked),
                "原仓只读范围不能用作新文档模板")
        role = template_source(directory, source, texts)
        result.append({"directory": directory, "source": source, "category": role})
    return result


def route_table(documents: list[dict], overrides: dict) -> dict:
    """Prefer the original authority. Only the overview of a collection needs to be resident."""
    require(isinstance(overrides, dict) and overrides.keys() <= TASKS.keys(), "routes 需要已知任务名称")
    available = {}
    for row in documents:
        path = row["path"]
        if not is_frozen(path) and not path.endswith("/" + SKILL_SUFFIX) and path not in LOCAL:
            available.setdefault(row["category"], []).append(path)
    table = {}
    for task, (_, roles) in TASKS.items():
        if task in overrides:
            routes = overrides[task]
            require(isinstance(routes, list) and routes and all(
                any(path in files for files in available.values()) for path in routes), f"查阅表指向未登记的文档 {task}")
        else:
            routes = []
            for role in roles:
                names = available.get(role, [])
                if role == "agent_note":
                    names = sorted({"/".join(p.split("/")[:3]) + "/" for p in names if len(p.split("/")) >= 5})
                    if task != "alternative":
                        names = [s for s in names if s.endswith("/implemented/")]
                elif len(names) > 3:
                    names = sorted({n if "/" not in n else "/".join(n.split("/")[:min(2, n.count("/"))]) + "/"
                                    for n in names})
                routes.extend(names)
        table[task] = list(dict.fromkeys(routes))
    return table


def render_skill(routes: dict) -> str:
    lines = [
        "---", "name: use-project-docs",
        "description: 本工作区的任务查阅规则。开发、排障、比较方案或修订文档时按需找权威原文。", "---", "",
        "# 按任务查阅本仓文档", "",
        "先看当前目录适用的 AGENTS.md。只查与本次任务直接相关的章节和路径。简单改字无需额外检索。", "",
        "| 当前任务 | 优先查阅 |", "| --- | --- |",
    ]
    for task, (label, _) in TASKS.items():
        links = "、".join(f"`{p}`" for p in routes[task]) or "按任务定位现有公开说明，缺少依据就明确说明"
        lines.append(f"| {label} | {links} |")
    lines.extend([
        "", "路径相对仓库根目录。目录内先看说明和主题索引，再定位具体记录。回答附原文件路径和章节。", "",
        "现行说明定义职责和行为。已实施笔记解释取舍，提案尚未采纳，废案只用于核对否决理由与重启条件，归档只供追溯。若规则相互冲突，分别列出依据，交由维护者判断。", "",
        "若已有 Steward 工具且需核对未审变化，可以用 `steward_search(cwd=当前工作区绝对路径, scopes=['pending_docs'])` 查相关摘要。只提示标题、类别、待审原因和定位，标明尚未生效。没有工具或查询失败时，继续使用仓内原文。", "",
        "此技能只负责查阅，不提交候选、发起审批或执行回写。", "",
    ])
    return "\n".join(lines)


@dataclass
class Plan:
    repo: Path
    common: Path
    head: str
    observations: dict = field(default_factory=dict)
    writes: list = field(default_factory=list)
    questions: list = field(default_factory=list)
    local: list = field(default_factory=list)

    def observe(self, root: Path, path: str, limit=MAX_METADATA_BYTES):
        before = read(root, path, limit)
        key = (root, path)
        if key in self.observations:
            require(self.observations[key] == before, f"规划中已变化 {path}", "STALE_PLAN")
        self.observations[key] = before
        return before

    def propose(self, root: Path, path: str, payload: bytes, mode=0o644):
        existed = self.observe(root, path)
        updated = File(payload, existed.mode if existed and path != RECEIPT else mode)
        if existed != updated:
            self.writes.append((root, path, existed, updated))

    def output(self, receipt: dict, routes: dict) -> dict:
        changes = []
        for root, path, before, after in self.writes:
            display = path if root == self.repo else "<git-common-dir>/" + path
            diff = difflib.unified_diff(
                before.text().splitlines(keepends=True) if before else [], after.text().splitlines(keepends=True),
                fromfile="a/" + display if before else "/dev/null", tofile="b/" + display,
            )
            changes.append({"path": display, "diff": "".join(
                line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)})
        preview = {"status": "needs_approval" if changes else "unchanged", "receipt": receipt,
                   "changes": changes, "conflicts": self.questions, "routes": routes}
        observations = {str(root / name): [digest(old.data), old.mode] if old else None
                        for (root, name), old in self.observations.items()}
        preview["approval_id"] = digest(encode([preview, observations, self.head]))
        return preview


def ignored(repo: Path, name: str) -> bool:
    return bool(git(repo, "check-ignore", "--", name, allow_missing=True))


def reserve_local(plan: Plan, tracked: set[str], spec: dict) -> None:
    requested = spec.get("personal", [])
    require(isinstance(requested, list) and all(name in LOCAL for name in requested), "仅限三份本地个人文档")
    exclude = plan.observe(plan.common, "info/exclude")
    append = []
    for name in LOCAL:
        if name in tracked:
            require(name not in requested, f"个人文件已被 Git 跟踪，不能直接启用 {name}")
            plan.questions.append(f"{name} 已跟踪，保留原状，不允许按个人文件写入")
            continue
        source = plan.observe(plan.repo, name, MAX_DOCUMENT_BYTES)
        if source is None and name not in requested:
            continue
        if source is not None:
            source.text()  # An unrelated binary must not become writable.
        if not ignored(plan.repo, name):
            require(source is not None, f"请先在原仓约定并忽略 {name}")
            append.append("/" + name)
        plan.local.append(name)
    if append:
        prior = exclude.data if exclude else b""
        separator = b"\n" if prior and not prior.endswith(b"\n") else b""
        plan.propose(plan.common, "info/exclude", prior + separator + ("\n".join(append) + "\n").encode())


def cannot_share(name: str, tracked: set[str], plan: Plan, layout: dict) -> bool:
    return not allows_layout(layout, name) or (name not in tracked and ignored(plan.repo, name))


def collect(plan: Plan, tracked: set[str], layout: dict, budgets: dict, spec: dict) -> dict[str, str]:
    untracked = git(plan.repo, "ls-files", "--others", "--exclude-standard", "-z", "--", "*.md")
    texts = {}
    for name in sorted(tracked | {os.fsdecode(p) for p in untracked.split(b"\0") if p}):
        if (not name.lower().endswith(".md") or name in LOCAL or SKIP.intersection(name.split("/"))
                or name.startswith(".") and not name.startswith((".agents/", ".agent/", ".codex/", ".hermes/"))):
            continue
        try:
            source = plan.observe(plan.repo, relative(name), MAX_DOCUMENT_BYTES)
            if source is not None:
                texts[name] = source.text()
                require("\0" not in texts[name], f"文档包含二进制内容 {name}")
        except (Error, OSError, UnicodeError) as exc:
            if PurePosixPath(name).name in RULE_NAMES or name.endswith("/" + SKILL_SUFFIX):
                raise Error("INVALID_GUIDANCE", f"不能核对仓库规则 {name}") from exc
            plan.questions.append(f"无法核对 {name}，排除该文件")
            texts.pop(name, None)
    additions = spec.get("additions", {})
    require(isinstance(additions, dict), "additions 需要文件和实际正文")
    for name, body in additions.items():
        require(relative(name).endswith(".md") and (name in {"README.md", "AGENTS.md"}
                or name.startswith("docs/") and category(name) not in {"skill", "standing_rule", "postmortem"})
                and not is_frozen(name) and not PROTECTED_PATH.search(name)
                and not NON_DOC_CONTENT.intersection(name.casefold().split("/"))
                and not cannot_share(name, tracked, plan, layout),
                f"禁止新增此文件 {name}")
        require(isinstance(body, str) and body.strip() and "\0" not in body
                and any(s.strip() and not s.startswith("#") for s in body.splitlines()), f"缺少实际正文 {name}")
        current = plan.observe(plan.repo, name)
        if current:
            require(current.text() == body or name == "AGENTS.md" and current.text().startswith(body.rstrip()),
                    f"已有文档不得被覆盖 {name}")
            continue
        require(name not in tracked, f"不恢复本地删除的文件 {name}")
        check_budget(name, body, budgets)
        texts[name] = body
        if name != "AGENTS.md":
            plan.propose(plan.repo, name, body.encode())
    return texts


def add_entry(plan: Plan, texts: dict, tracked: set[str], layout: dict, budgets: dict, spec: dict) -> str:
    repo = plan.repo
    skill = skill_location(set(texts), layout, spec.get("skill_path", ""))
    for name in ("AGENTS.md", skill):
        require(name in texts or name not in tracked and plan.observe(repo, name) is None,
                f"拒绝覆盖未审核或本地已删除的入口 {name}")
        require(not cannot_share(name, tracked, plan, layout), f"仓库未允许共享 {name}")
    link = f"[use-project-docs]({skill})"
    agents = texts.get("AGENTS.md", "# AGENTS.md\n")
    if link not in agents:
        require(not PROTECTED.search(agents), "AGENTS.md 有生成区域，请用原仓维护入口添加查阅链接")
        newline = "\r\n" if "\r\n" in agents else "\n"
        suffix = f"涉及设计、接口、排障、流程或文档修订时，按 {link} 查阅本仓权威说明。"
        if agents and not agents.endswith(newline):
            agents += newline
        agents += ("" if not agents or agents.endswith(newline * 2) else newline) + suffix + newline
        check_budget("AGENTS.md", agents, budgets)
        orig = plan.observe(repo, "AGENTS.md")
        plan.propose(repo, "AGENTS.md", agents.encode("utf-8-sig" if orig and orig.data.startswith(b"\xef\xbb\xbf") else "utf-8"))
    elif plan.observe(repo, "AGENTS.md") is None:
        plan.propose(repo, "AGENTS.md", agents.encode())
    texts["AGENTS.md"] = agents
    texts.setdefault(skill, "")
    return skill


def document_grants(plan: Plan, texts: dict, layout: dict, spec: dict) -> tuple[list, set]:
    roles = spec.get("roles", {})
    require(isinstance(roles, dict) and roles.keys() <= texts.keys() and set(roles.values()) <= CUSTOM_ROLES,
            "roles 只能为现有文档指定已知职责")
    blocked = spec.get("read_only", [])
    require(isinstance(blocked, list) and all(isinstance(name, str) for name in blocked), "read_only 需要路径列表")
    blocked = set(map(relative, blocked)) | protected_links(texts, roles)
    require(type(spec.get("write_enabled", True)) is bool, "write_enabled 必须为布尔值")
    docs = []
    for name, body in sorted(texts.items()):
        original = category(name)
        role = roles.get(name, original)
        protected = protected_document(name, original, body.encode())
        require(role == original or not protected, f"不可重定义受保护文档 {name}")
        if PROTECTED.search(body):
            blocked.add(name)
        is_blocked = read_only(name, blocked)
        edit = (not protected and not is_blocked and editable_doc(name, role, roles)
                and allows_layout(layout, name))
        docs.append({"path": name, "category": role, "access": "edit" if edit else "read"})
    docs.extend({"path": name, "category": LOCAL[name],
                 "access": "local" if name not in blocked else "read"} for name in plan.local)
    return docs, blocked


def governing_rules(plan: Plan, texts: dict, docs: list[dict], approved_templates: list[dict]) -> tuple[dict, set]:
    """Bind authorizing rules to final bytes. Ordinary prose is checked for a ban independently."""
    directories = {PurePosixPath(".")}
    for row in docs:
        if row["access"] in {"edit", "local"}:
            directories.update(PurePosixPath(row["path"]).parents)
    for row in approved_templates:
        directory = PurePosixPath(row["directory"])
        directories.update([directory, *directory.parents])
    names = {str(d / leaf) for d in directories for leaf in RULE_NAMES}
    names.update(row["path"] for row in docs if row["category"] == "standing_rule"
                 and PurePosixPath(row["path"]).name not in RULE_NAMES and not is_frozen(row["path"]))
    denied_by = {name for name, text in texts.items() if has_current_ban(name, text, standing=name in names)}
    pending = {name: after for root, name, _, after in plan.writes if root == plan.repo}
    fingerprints = {}
    for name in sorted(names | denied_by | RULE_SETTINGS):
        # Probe ancestors directly so Git-ignored instructions also invalidate stale grants.
        source = pending.get(name) or plan.observe(plan.repo, name)
        if source is not None:
            if name not in texts and name not in RULE_SETTINGS and has_current_ban(name, source.text()):
                denied_by.add(name)
            fingerprints[name] = digest(source.data)
    return fingerprints, denied_by


def registration_unchanged(plan: Plan, previous: dict, receipt: dict) -> bool:
    """A later commit does not renew grants. Changed scope or rewritten history requires review."""
    if plan.writes or {**previous, "baseline_oid": plan.head} != receipt:
        return False
    baseline = previous.get("baseline_oid")
    if baseline == plan.head:
        return True
    if not plan.head or not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", baseline):
        return False
    if not git(plan.repo, "rev-parse", "--verify", "--quiet", baseline + "^{commit}", allow_missing=True):
        return False
    base = git(plan.repo, "merge-base", baseline, plan.head, allow_missing=True)
    return base.decode().strip() == baseline


def discover(repo: Path, spec: dict) -> tuple[Plan, dict]:
    common, head = identity(repo)
    plan = Plan(repo, common, head)
    old_receipt = json_file(plan.observe(common, RECEIPT))
    key = digest(str(common).encode())[:12]
    if old_receipt and (old_receipt.get("repo_key") != key or old_receipt.get("main_worktree") != str(repo)):
        old_receipt = {}
        plan.questions.append("原标识属于其他检出，请重新核对本仓的文档归属")
    preferences = {k: v for k, v in old_receipt.get("options", {}).items() if k in REMEMBERED}
    spec = {**preferences, **spec}
    layout = json_file(plan.observe(repo, "repo-layout.json"))
    budgets = json_file(plan.observe(repo, "doc-budgets.json"))
    tracked = {os.fsdecode(p) for p in git(repo, "ls-files", "--cached", "-z").split(b"\0") if p}
    require(not git(repo, "ls-files", "--unmerged", "-z"), "请先处理未解决的 Git 冲突")
    reserve_local(plan, tracked, spec)
    texts = collect(plan, tracked, layout, budgets, spec)
    report_conflicts(plan, texts)
    skill = add_entry(plan, texts, tracked, layout, budgets, spec)
    docs, blocked = document_grants(plan, texts, layout, spec)
    routes = route_table(docs, spec.get("routes", {}))
    body = render_skill(routes)
    if texts[skill] != body:
        if plan.observe(repo, skill) is not None:
            require(not PROTECTED.search(texts[skill]), "不改写生成区中的技能")
            require(old_receipt.get("skill_sha256") == digest(texts[skill].encode()) or spec.get("replace_skill") is True,
                    "现有同名 Skill 有不同内容。需要显式复核并指定 replace_skill")
        check_budget(skill, body, budgets)
        plan.propose(repo, skill, body.encode())
    for target_root, name, *_ in plan.writes:
        require(target_root != repo or not read_only(name, blocked), f"初始化不能改写只读文件 {name}")
    enabled = spec.get("write_enabled", True)
    approved_templates = templates(texts, blocked, spec, plan.questions) if enabled else []
    fingerprints, denied_by = governing_rules(plan, texts, docs, approved_templates)
    if denied_by or not enabled:
        enabled = False
        approved_templates = []
        for doc in docs:
            doc["access"] = "read"
        plan.questions.append("本仓只开放查阅，禁用回写。依据 " + ("、".join(sorted(denied_by)) or "初始化方案"))
    receipt = {
        "schema_version": SCHEMA_VERSION, "repo_key": key,
        "main_worktree": str(repo), "branch": "main", "baseline_oid": head,
        "skill_path": skill, "skill_sha256": digest(body.encode()), "write_enabled": enabled,
        "documents": docs, "templates": approved_templates, "rules_sha256": fingerprints,
    }
    if options := {k: v for k, v in spec.items() if k in REMEMBERED}:
        receipt["options"] = options
    if registration_unchanged(plan, old_receipt, receipt):
        receipt = old_receipt
    payload = encode(receipt)
    require(len(payload) <= MAX_METADATA_BYTES, "初始化标识超出读取预算")
    plan.propose(common, RECEIPT, payload, 0o600)
    return plan, plan.output(receipt, routes)


def replace_file(folder: int, leaf: str, before: File | None, after: File | None) -> None:
    if after is None:
        require(read_at(folder, leaf) == before, "有外部更改，未覆盖", "STALE_PLAN")
        os.unlink(leaf, dir_fd=folder)
        return
    temporary = ".bbx-doc-init-" + secrets.token_hex(12)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(after.data)
            os.fchmod(fd, after.mode)
            stream.flush()
            os.fsync(fd)
        require(read_at(folder, leaf) == before, f"文件已变化 {leaf}", "STALE_PLAN")
        if before is None:
            os.link(temporary, leaf, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
        else:
            os.replace(temporary, leaf, src_dir_fd=folder, dst_dir_fd=folder)
    finally:
        try:
            os.unlink(temporary, dir_fd=folder)
        except FileNotFoundError:
            pass


def check_current(plan: Plan):
    require(identity(plan.repo) == (plan.common, plan.head), "提交或主工作树已变化", "STALE_PLAN")
    for (root, name), original in plan.observations.items():
        require(read(root, name) == original, f"文件已变化 {name}", "STALE_PLAN")
    for path in plan.local:
        require(ignored(plan.repo, path), f"{path} 未被 Git 忽略", "LOCAL_EXCLUSION_FAILED")


def apply_changes(plan: Plan) -> None:
    created, undo = [], []
    try:
        for root, name, before, after in plan.writes:
            if root == plan.common and name == RECEIPT:
                check_current(plan)
            with parent_directory(root, name, created) as (fd, leaf):
                replace_file(fd, leaf, before, after)
                undo.append((os.dup(fd), leaf, after, before))
            plan.observations[root, name] = after
        check_current(plan)
    except BaseException:
        conflicts = []
        for fd, leaf, after, before in reversed(undo):
            try:
                replace_file(fd, leaf, after, before)
            except (Error, OSError):
                conflicts.append(leaf)
        for fd, name in reversed(created):
            try:
                os.rmdir(name, dir_fd=fd)
            except OSError:
                conflicts.append(name)
        if conflicts:
            raise Error("RECOVERY_REQUIRED", f"保留外部改动，请核对 {conflicts}")
        raise
    finally:
        for fd, *_ in undo + created:
            os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("plan", "apply"):
        command = commands.add_parser(action)
        command.add_argument("--repo-path", type=Path, required=True)
        command.add_argument("--spec", type=Path, help="reviewed overrides in an external JSON file")
        if action == "apply":
            command.add_argument("--approval-id", required=True)
    args = parser.parse_args()
    try:
        repo = args.repo_path.resolve(strict=True)
        spec = {}
        if args.spec:
            path = args.spec.resolve(strict=True)
            require(not path.is_relative_to(repo), "请提供仓外 JSON 方案")
            spec = json_file(read(path.parent, path.name))
            require(spec.keys() <= REMEMBERED | {"replace_skill", "additions"}, "不支持的方案字段")
        if args.command == "plan":
            _, result = discover(repo, spec)
        else:
            common, _ = identity(repo)
            lock = os.open(common, DIR_FLAGS)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                plan, result = discover(repo, spec)
                require(result["approval_id"] == args.approval_id, "方案已变化，请重新预览", "STALE_PLAN")
                apply_changes(plan)
                if plan.writes:
                    result["status"] = "initialized"
            finally:
                os.close(lock)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (Error, OSError, ValueError, TypeError, AttributeError) as exc:
        print(json.dumps({"error": {"code": getattr(exc, "code", "INVALID_INIT"), "message": str(exc)}},
                         ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
