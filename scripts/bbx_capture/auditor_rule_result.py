"""Apply FAIL precedence and require affirmative evidence for every PASS."""

from .audit_contract import FAIL, INSUFFICIENT, PASS


class Result:
    def __init__(self):
        self.covered = set()
        self.gaps = set()
        self.errors = []
        self.references = []
        self.fail_refs = []

    @staticmethod
    def _refs(items, refs):
        for item in items:
            ref = item if isinstance(item, dict) else item.ref
            if ref and ref not in refs:
                refs.append(ref)

    def cover(self, key, frames):
        if frames:
            self.covered.add(key)
            self._refs(frames, self.references)

    def need(self, key, frames=()):
        self.gaps.add(key)
        self._refs(frames, self.references)

    def fail(self, reason, frames=()):
        if reason not in self.errors:
            self.errors.append(reason)
        self._refs(frames, self.fail_refs)

    def fields(self, key, frame, reason, *fields):
        missing = False
        wrong = False
        for actual, expected in fields:
            if actual is None:
                missing = True
            elif callable(expected):
                wrong |= not expected(actual)
            else:
                wrong |= type(actual) is not type(expected) or actual != expected
        if wrong:
            self.fail(reason, [frame])
        if missing:
            self.need(key, [frame])
        elif not wrong:
            self.cover(key, [frame])

    def verdict(self, spec):
        gaps = self.gaps | (set(spec.required_evidence) - self.covered)
        if self.errors:
            status, reason, refs = FAIL, "；".join(self.errors), self.fail_refs
        elif gaps:
            status, reason, refs = INSUFFICIENT, "缺少所需证据 " + "、".join(sorted(gaps)), self.references
        else:
            status, reason, refs = PASS, "所需证据已核验", self.references
        return {"id": spec.id, "group": spec.group, "title": spec.title, "status": status,
                "reason": reason, "refs": refs, "required_evidence": list(spec.required_evidence)}
