"""Public entry points for BBX capture bundle and Antigravity session audits."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .audit_contract import ALL_MODES, BUNDLE_SCHEMA, FAIL, INSUFFICIENT, MODE_REHEARSAL, MODE_SESSION_AUDIT
from .auditor_artifacts import load_artifacts
from .auditor_input import Evidence, bundle_path, capture_frame, event_path, jsonl, load_json, obj, related, sanitize, sequence
from .auditor_rules import evaluate
from .auditor_transcript import transcripts
from .capture_schema import CaptureWriter
from .report_render import atomic_text, build_report, private_directory, report_documents, write_report
from .runtime_contract import contract_provenance, prompt_hashes

__all__ = ["audit_bundle", "audit_session", "run_audit_bundle_cli", "run_audit_session_cli"]
_ROUTES = ("run_id", "dispatch_id", "session_id", "rpc_id", "thread_id", "turn_id")


class AuditInputError(FileNotFoundError):
    """A required audit input is missing or has the wrong file type."""


def _capture_provenance(evidence, trusted_contract):
    declared = obj(evidence.manifest.get("capture_contract"))
    if not declared:
        frames = evidence.get("capture_contract")
        if frames:
            declared = frames[0].data
    return {key: declared[key] for key in trusted_contract if isinstance(declared.get(key), str)} or None


def _audit(evidence, mode, out_dir, strict):
    rules = evaluate(evidence, mode)
    trusted_contract = contract_provenance()
    provenance = {"capture": _capture_provenance(evidence, trusted_contract), "auditor": trusted_contract}
    report = build_report(mode, rules, evidence.metrics, evidence.artifacts, provenance)
    documents = report_documents(report)
    # Evaluate the serialized reports as well as the original capture. References
    # and metrics are projected before rendering so raw diagnostics stay in input.
    if any(sanitize(doc) != doc for doc in documents[1:]):
        rule = next(rule for rule in rules if rule["id"].startswith("G5.3_"))
        rule.update(status=FAIL, reason="报告序列化后检测到未脱敏凭据",
                    refs=[{"artifact": name} for name in ("report.json", "report.md")])
        documents = report_documents(build_report(mode, rules, evidence.metrics, evidence.artifacts, provenance))
    write_report(out_dir, documents)
    result = documents[0]
    code = 1 if result["overall"] == FAIL else 2 if strict and result["overall"] == INSUFFICIENT else 0
    return result, code


def _extra_log(evidence, path, layer, label):
    if path is None or not path.is_file():
        return
    count = 0
    for line, raw, _ in jsonl(path):
        if raw is not None and (frame := capture_frame(raw, line, default_layer=layer)).event:
            evidence.add(frame)
            count += 1
    evidence.artifacts[label] = {"present": True, "frames": count}


def audit_bundle(bundle_dir: Path, *, out_dir: Path | None = None, strict: bool = False) -> tuple[dict, int]:
    """Audit available capture evidence and write reports to the selected directory."""
    bundle_dir = Path(bundle_dir)
    if not bundle_dir.is_dir():
        raise AuditInputError(f"--bundle-dir requires an existing directory: {bundle_dir}")
    manifest = obj(load_json(bundle_dir / "manifest.json"))
    mode = manifest.get("mode")
    if mode not in ALL_MODES:
        mode = MODE_REHEARSAL
    evidence = Evidence(manifest)
    capture_log = bundle_path(bundle_dir, manifest, "capture.jsonl", "capture_log")
    evidence.load_capture(capture_log)
    parent = gateway = pool = None
    children = []
    if manifest:
        parent = event_path(bundle_dir, manifest, "transcript_path", "transcript")
        children = [path for raw in sequence(manifest.get("subagent_transcripts"))
                    if (path := related(bundle_dir, raw)) is not None]
        gateway = event_path(bundle_dir, manifest, "gateway_log")
        pool = event_path(bundle_dir, manifest, "pool_stderr_log")
    events = bundle_path(bundle_dir, manifest, "events", "events_dir", "event_dir")
    evidence.load_events(events, (parent, *children, capture_log, gateway, pool))
    _extra_log(evidence, gateway, "gateway_net", "gateway_log")
    _extra_log(evidence, pool, "codex_rpc", "pool_stderr_log")
    transcripts(evidence, parent, children)
    load_artifacts(evidence, bundle_path(bundle_dir, manifest, "artifacts", "artifacts_dir"))
    return _audit(evidence, mode, out_dir if out_dir is not None else bundle_dir, strict)


def _write_capture(evidence, out_dir):
    with TemporaryDirectory(prefix=".capture-", dir=out_dir) as directory:
        temporary = Path(directory) / "capture.jsonl"
        temporary.touch(mode=0o600)
        temporary.chmod(0o600)
        writer = CaptureWriter(temporary, identify_rpc_connection=False)
        for frame in evidence.frames:
            fields = {key: frame.data.get(key) for key in _ROUTES}
            payload = {key: value for key, value in frame.data.items() if key not in _ROUTES}
            payload.update(frame.ref)
            payload["source_moment"] = frame.moment
            cleaned = sanitize(payload)
            writer.write(frame.layer, frame.event, cleaned, **sanitize(fields),
                         redacted=bool(frame.data.get("redacted") or payload != cleaned))
        os.replace(temporary, out_dir / "capture.jsonl")


def audit_session(*, transcript: Path, out_dir: Path, subagent_transcripts: list[Path] = (),
                  events_dir: Path | None = None, capture_log: Path | None = None,
                  plugin_root: Path | None = None, strict: bool = False) -> tuple[dict, int]:
    """Normalize transcripts, local events and optional live RPC capture, then audit them."""
    parent = Path(transcript)
    if not parent.is_file():
        raise AuditInputError(f"--transcript requires an existing file: {parent}")
    out_dir = private_directory(out_dir)
    manifest = {"schema": BUNDLE_SCHEMA, "mode": MODE_SESSION_AUDIT,
                "expected_prompts": prompt_hashes(plugin_root),
                "capture_log": "capture.jsonl"}
    children = [Path(path) for path in subagent_transcripts]
    live = Path(capture_log) if capture_log is not None else None
    evidence = Evidence(manifest)
    evidence.load_capture(live)
    evidence.load_events(Path(events_dir) if events_dir is not None else None,
                         (parent, *children, live, out_dir / "capture.jsonl"))
    transcripts(evidence, parent, children)
    load_artifacts(evidence, Path(events_dir) if events_dir is not None else None)
    _write_capture(evidence, out_dir)
    if live is None:
        evidence.capture_complete = True
    manifest["source_integrity"] = evidence.source_integrity()
    if capture_contract := _capture_provenance(evidence, contract_provenance()):
        manifest["capture_contract"] = capture_contract
    evidence.artifacts.update(capture="capture.jsonl", manifest="manifest.json")
    atomic_text(out_dir / "manifest.json", json.dumps(sanitize(manifest), indent=2, ensure_ascii=True) + "\n")
    return _audit(evidence, MODE_SESSION_AUDIT, out_dir, strict)


def run_audit_bundle_cli(args) -> int:
    _, code = audit_bundle(args.bundle_dir, out_dir=args.out_dir, strict=args.strict)
    return code


def run_audit_session_cli(args) -> int:
    _, code = audit_session(transcript=args.transcript, out_dir=args.out_dir,
                            subagent_transcripts=args.subagent_transcript, events_dir=args.events_dir,
                            capture_log=args.capture_log, plugin_root=args.plugin_root, strict=args.strict)
    return code
