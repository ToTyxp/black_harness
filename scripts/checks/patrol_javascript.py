"""Read local Knip findings and reconcile them with host entry points."""

import json
import os
from pathlib import Path
import subprocess
import tempfile

from .patrol_evidence import JS_SUFFIXES


def _relative(root, name):
    if not isinstance(name, str):
        raise ValueError("Knip reported a non-string file path")
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Knip reported a file outside the archived tree")
    return path.relative_to(root)


def _findings(root, report, entries):
    if not isinstance(report, dict) or not isinstance(report.get("files"), list) or not isinstance(report.get("issues"), list):
        raise ValueError("expected files and issues lists in the Knip response")
    for name in report["files"]:
        file = _relative(root, name)
        if root / file not in entries:
            yield f"JavaScript · {file}:1 · Knip found no module consumer"
    for item in report["issues"]:
        if not isinstance(item, dict):
            raise ValueError("expected a Knip issue object")
        file = _relative(root, item.get("file"))
        if root / file in entries:
            continue
        for export in item.get("exports", ()):
            if not isinstance(export, dict) or not isinstance(export.get("name"), str):
                raise ValueError("expected a named Knip export")
            line = export.get("line")
            line = line if type(line) is int and line > 0 else 1
            yield f"JavaScript · {file}:{line} · Knip found no consumer for export {export['name']}"


def findings(repo, root, files, entries):
    if not any(path.suffix in JS_SUFFIXES or path.name == "package.json" for path in files):
        return []
    knip = repo / "node_modules/.bin/knip"
    if not knip.is_file() or not os.access(knip, os.X_OK):
        return ["缺证 · JavaScript: local node_modules/.bin/knip is unavailable"]
    dependencies = root / "node_modules"
    if os.path.lexists(dependencies):
        return ["缺证 · JavaScript: archived node_modules prevents use of the local Knip installation"]
    dependencies.symlink_to(knip.parent.parent, target_is_directory=True)
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json", prefix=".bbx-knip-", dir=root) as config:
            entry_files = sorted(path.relative_to(root).as_posix() for path in entries if path.suffix in JS_SUFFIXES)
            config_data = {}
            if entry_files:
                config_data["entry"] = ["{index,src/index}.{js,jsx,ts,tsx,mjs,cjs,mts,cts}", *entry_files]
            json.dump(config_data, config)
            config.flush()
            result = subprocess.run(
                [str(knip), "--config", config.name, "--include", "files,exports", "--reporter", "json", "--no-exit-code"],
                cwd=root, capture_output=True, text=True, timeout=120,
                env={**os.environ, "COREPACK_ENABLE_NETWORK": "0", "npm_config_offline": "true",
                     "NO_UPDATE_NOTIFIER": "1"},
            )
        if result.returncode:
            return [f"缺证 · JavaScript: local Knip exited with status {result.returncode}"]
        return list(_findings(root, json.loads(result.stdout), entries))
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
        return [f"缺证 · JavaScript: could not read Knip evidence ({exc})"]
    finally:
        dependencies.unlink()
