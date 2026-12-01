"""Count existing findings without admitting new ones."""

from collections import Counter
from dataclasses import dataclass
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import tokenize


_DIGEST = re.compile(r"[0-9a-f]{64}")
_LAYOUT = {tokenize.COMMENT, tokenize.NL, tokenize.ENDMARKER, tokenize.ENCODING}


def fingerprint(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def python_fingerprint(source):
    """Hash Python tokens, retaining suite boundaries and literal spellings."""
    tokens = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in _LAYOUT:
            continue
        value = "" if token.type in {tokenize.INDENT, tokenize.DEDENT, tokenize.NEWLINE} else token.string
        tokens.append((token.type, value))
    return fingerprint(json.dumps(tokens, ensure_ascii=False, separators=(",", ":")))


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    invariant: str
    prescription: str
    digest: str = ""

    def format(self, gate_name):
        return f"{self.file}:{self.line}: [{gate_name}] {self.invariant} -> Fix: {self.prescription}"


def read_inventory(source):
    def unique_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate inventory key")
        return result

    inventory = json.loads(source, object_pairs_hook=unique_pairs)
    if not isinstance(inventory, dict):
        raise ValueError("expected a JSON object")
    for file, counts in inventory.items():
        path = PurePosixPath(file)
        if (file in {"", "."} or path.is_absolute() or ".." in path.parts or path.as_posix() != file
                or any(char in file for char in "\\\r\n\0") or not isinstance(counts, dict)):
            raise ValueError(f"invalid inventory entry for {file!r}")
        for digest, count in counts.items():
            if not _DIGEST.fullmatch(digest) or type(count) is not int or count <= 0:
                raise ValueError(f"expected a SHA-256 key and positive count in {file!r}")
    return inventory


def _open_inventory(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, encoding="utf-8")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        stream.close()
        raise ValueError("baseline must be a regular file")
    return stream


def _load_inventory(path):
    try:
        with _open_inventory(path) as stream:
            return read_inventory(stream.read())
    except FileNotFoundError:
        return {}


def _replace_inventory(path, baseline, counts):
    with _open_inventory(path) as baseline_stream:
        fcntl.flock(baseline_stream.fileno(), fcntl.LOCK_EX)
        original = os.fstat(baseline_stream.fileno())
        if not os.path.samestat(original, path.lstat()) or read_inventory(baseline_stream.read()) != baseline:
            raise ValueError("baseline changed while checking findings")
        _write_inventory(path, original.st_mode, counts)


def _write_inventory(path, original_mode, counts):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), stat.S_IMODE(original_mode))
            json.dump(counts, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def verify_inventory(gate_name, baseline_path, findings, prune=False):
    """Return a process status and print a prescription for every excess finding."""
    path = Path(baseline_path)
    try:
        baseline = _load_inventory(path)
    except (OSError, ValueError) as exc:
        print(Finding(str(path), 1, f"invalid baseline ({exc})", "restore the valid baseline").format(gate_name))
        return 1

    current = {}
    added = False
    for finding in sorted(findings, key=lambda item: (item.file, item.line, item.invariant)):
        file = finding.file
        digest = finding.digest or fingerprint(finding.invariant)
        counts = current.setdefault(file, Counter())
        counts[digest] += 1
        if counts[digest] > baseline.get(file, {}).get(digest, 0):
            print(finding.format(gate_name))
            added = True

    if added:
        return 1
    if baseline == current:
        return 0
    if prune:
        try:
            _replace_inventory(path, baseline, current)
        except (OSError, ValueError) as exc:
            print(Finding(str(path), 1, f"cannot prune baseline ({exc})",
                          "check the current baseline and rerun with --prune").format(gate_name))
            return 1
        return 0

    for file, counts in sorted(baseline.items()):
        remaining = current.get(file, {})
        if counts != remaining or file not in current:
            stale = sum(count - remaining.get(digest, 0) for digest, count in counts.items())
            print(Finding(file, 1, f"baseline is stale ({stale} retired findings)",
                          "rerun the gate with --prune").format(gate_name))
    return 1
