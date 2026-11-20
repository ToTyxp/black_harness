"""Recognize the Codex invocation shapes shared by the fake CLI and the tap."""

_VALUE_OPTIONS = {
    "-c", "--config", "-a", "--ask-for-approval", "--enable", "--disable", "-m", "--model",
    "-C", "--cd", "-p", "--profile", "--profile-v2", "-s", "--sandbox", "-i", "--image",
    "--local-provider", "--add-dir", "--remote", "--remote-auth-token-env", "--listen",
    "--output-schema", "-o", "--output-last-message",
}
_SHORT_VALUES = {option for option in _VALUE_OPTIONS if len(option) == 2}


class CodexArgs:
    def __init__(self, args):
        self.positionals = []
        self.options = []
        self.probe = False
        tokens = iter(args)
        for token in tokens:
            if token == "--":
                self.positionals.extend(tokens)
                break
            option, equals, value = token.partition("=")
            if not token.startswith("-") or token == "-":
                self.positionals.append(token)
            elif option in {"-h", "--help", "-V", "--version"}:
                self.probe = True
            elif option in _VALUE_OPTIONS:
                self.options.append((option, value if equals else next(tokens, None)))
            elif token[:2] in _SHORT_VALUES and not token.startswith("--"):
                self.options.append((token[:2], token[2:]))

    def value(self, *options):
        return next((value for option, value in reversed(self.options) if option in options), None)

    @property
    def command(self):
        return self.positionals[0] if self.positionals else None

    @property
    def is_debug_models(self):
        return self.positionals[:2] == ["debug", "models"]

    @property
    def resume_id(self):
        if self.positionals[:2] == ["exec", "resume"] and len(self.positionals) > 2:
            session = self.positionals[2]
            return None if session == "-" else session
        return None
