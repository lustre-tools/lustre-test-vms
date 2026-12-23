"""The header format of Lustre's ltsh.awk and ltsh_load()."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

FUNCTION = re.compile(r"^test_([A-Za-z0-9_]+) *\(\)")
SUBTEST = re.compile(r"(?:[0-9]+[A-Za-z]*|[A-Za-z_][A-Za-z0-9_]*)")
_ORDER = re.compile(r"(?m)^[ \t]*LTSH_ORDER(\+?)=\(")
_BOUNDARIES = re.compile(
    r"""(?m)^[ \t]*ltsh_run_before[ \t]+['"]?([0-9A-Za-z_]+)['"]?(?=[ \t#;]|$)"""
)


def script_order(text: str) -> list[str]:
    """The literal order configured before build_test_filter."""
    order: list[str] = []
    for match in _ORDER.finditer(text):
        words = shlex.shlex(
            text[match.end() :], posix=True, punctuation_chars="()"
        )
        words.whitespace_split = True
        if not match[1]:
            order.clear()
        for word in words:
            if word == ")":
                break
            order.append(word)
        else:
            raise ValueError("unterminated array")
    return order


def script_boundaries(text: str) -> set[str]:
    return set(_BOUNDARIES.findall(text))


STATES = {"mounted", "unmounted", "stopped", "formatted"}
MODIFIES = set(
    "fail_loc tunables config mount format pools layout quota changelog "
    "hsm nodemap lnet debug".split()
)
OBSERVES = set(
    "stats grant free_space free_inodes changelog debug_log console locks".split()
)
FIELDS = set(
    "summary description jira commit keywords duration requires start end fsck "
    "expect slow always_except modifies observes fills".split()
)
MERGED = {"keywords", "modifies", "observes"}
_BOUNDARY = re.compile(r":(?=[ \t]|$)")
_COMMENT = re.compile(r"[ \t]+#.*")
_STARTS_QUOTED = "`*&!%@{|>"


def _scalar(text: str) -> str:
    if text.startswith('"'):
        end = text.find('"', 1)
        if end != -1:
            return text[1:end]
    if text.startswith("'"):
        match = re.match(r"'((?:[^']|'')*)", text)
        assert match is not None
        value = match[1].replace("''", "'")
        return value if text[match.end() :].startswith("'") else "'" + value
    return _COMMENT.sub("", text)


def _quote_error(text: str) -> str:
    if text.startswith(('"', "'")):
        return ""
    plain = _COMMENT.sub("", text)
    if _BOUNDARY.search(plain):
        return 'has ": "'
    if plain and plain[0] in _STARTS_QUOTED:
        return f'starts with "{plain[0]}"'
    return ""


@dataclass
class _Block:
    key: str
    indent: int
    folded: bool
    dedent: int | None = None
    blank: int = 0
    text: str = ""

    def add(self, line: str, indent: int) -> None:
        if not line.strip(" \t"):
            self.blank += 1
            return
        if self.dedent is None:
            self.dedent = indent
        if self.text:
            if self.folded:
                self.text += r"\n" if self.blank else " "
            else:
                self.text += r"\n" * (self.blank + 1)
        self.text += line[self.dedent :]
        self.blank = 0


@dataclass
class _Parser:
    values: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    current: dict[str, str] = field(default_factory=dict)
    keys: list[tuple[int, str]] = field(default_factory=list)
    block: _Block | None = None
    doc: int = 0
    active: bool = False
    code: bool = False
    pending: bool = False
    first_test: int = 0
    end: int = 0
    cut: int = 0
    cut_seen: bool = False

    def close(self, end: int) -> None:
        self.flush()
        self.active = False
        self.end = end

    def flush(self) -> None:
        if self.block is not None:
            self.current[self.block.key] = self.block.text
            self.block = None

    def start(self) -> None:
        self.unattached()
        self.doc += 1
        self.active = True
        self.pending = self.doc > 1
        self.current = {} if self.pending else self.values
        self.keys.clear()
        self.cut = 0

    def unattached(self) -> None:
        if self.pending:
            self.errors.append(
                f"line {self.end}: header not followed by test_NNN()"
            )
            self.pending = False

    def noncomment(self, line: str, number: int) -> None:
        blank = not line.strip(" \t")
        if self.active:
            self.close(number - 1)
            self.cut = number if blank else 0
            self.cut_seen = False
        if blank:
            if self.cut_seen:
                self.cut = 0
            return
        self.cut = 0
        func = FUNCTION.match(line)
        if not self.code and self.doc == 1 and func:
            if not any(k.startswith("subtests.") for k in self.values):
                self.first_test = self.end
        self.code = True
        if not self.pending:
            return
        if not func:
            self.unattached()
            return
        prefix = "subtests." + func[1]
        if any(k == prefix or k.startswith(prefix + ".") for k in self.values):
            self.errors.append(
                f"line {self.end}: test_{func[1]} already has a header"
            )
        else:
            self.values.update(
                (prefix + "." + k, v) for k, v in self.current.items()
            )
        self.pending = False

    def comment(self, line: str, number: int) -> None:
        marker = line.rstrip(" \t")
        if not self.active:
            if self.cut and marker == "...":
                self.errors.append(
                    f'line {self.cut}: blank line ends the header before "..." '
                    f'on line {number}, use "#" instead'
                )
                self.cut = 0
            self.cut_seen = bool(self.cut)
            if marker == "---" and (self.doc or not self.code):
                self.start()
            return
        if marker in {"---", "..."}:
            self.close(number - (marker == "---"))
            if marker == "---":
                self.start()
            return
        indent = len(line) - len(line.lstrip(" "))
        if self.block is not None:
            if not line.strip(" \t") or indent > self.block.indent:
                self.block.add(line, indent)
                return
            self.flush()
        body = line[indent:]
        if not body.strip(" \t") or body.lstrip(" \t").startswith("#"):
            return
        if body == "-" or body.startswith(("- ", "-\t")):
            self.entry(body[1:].strip(" \t"), indent, number, item=True)
        else:
            self.entry(body, indent, number)

    def entry(
        self, body: str, indent: int, number: int, *, item: bool = False
    ) -> None:
        while self.keys and self.keys[-1][0] >= indent + item:
            self.keys.pop()
        if item:
            value = body
        else:
            colon = _BOUNDARY.search(body)
            if not colon:
                self.errors.append(
                    f'line {number}: expected "key: value", not "{body}"'
                )
                return
            self.keys.append(
                (indent, _scalar(body[: colon.start()].strip(" \t")))
            )
            value = body[colon.end() :].strip(" \t")
            if not value or value.startswith("#"):
                return
        key = ".".join(k for _, k in self.keys)
        if not item:
            self.keys.pop()
        if not item and value.startswith("["):
            value = re.sub(r"\][ \t]+#.*$", "]", value)
        if not item and re.fullmatch(r"[|>][-+]?", value):
            self.block = _Block(key, indent, value.startswith(">"))
        elif not item and value.startswith("[") and value.endswith("]"):
            self.current[key] = " ".join(
                s
                for part in value[1:-1].split(",")
                if (s := _scalar(part.strip(" \t")))
            )
        elif not item and value.startswith(("[", "{")):
            self.errors.append(
                f'line {number}: unsupported flow value "{value}"'
            )
        elif why := _quote_error(value):
            self.errors.append(f'line {number}: quote "{value}", which {why}')
        else:
            scalar = _scalar(value)
            if item and self.current.get(key):
                scalar = self.current[key] + r"\n" + scalar
            self.current[key] = scalar


def flatten(text: str) -> tuple[dict[str, str], list[str]]:
    """Return the path/value pairs emitted by ltsh.awk."""
    parser = _Parser()
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    for number, line in enumerate(lines, 1):
        if line.startswith("#"):
            parser.comment(line[1:].removeprefix(" "), number)
        else:
            parser.noncomment(line, number)
    if parser.active:
        parser.close(len(lines))
    parser.unattached()
    if not parser.doc:
        parser.errors.append("no YAML header found")
    elif parser.doc > 1 and parser.first_test:
        parser.errors.append(
            f"line {parser.first_test}: missing file header before the first subtest header"
        )
    return parser.values, parser.errors


@dataclass
class Header:
    path: Path
    values: dict[str, str]
    start: str = "mounted"
    end: str = "mounted"
    errors: list[str] = field(default_factory=list)

    def words(self, key: str) -> list[str]:
        return self.values.get(key, "").split()

    @property
    def state_changes(self) -> set[str]:
        changes = set()
        if (self.start, self.end) != ("mounted", "mounted") or self.values.get(
            "fsck"
        ):
            changes.add("mount")
        if "formatted" in (self.start, self.end):
            changes.add("format")
        return changes

    @property
    def modifies(self) -> set[str] | None:
        if "modifies" not in self.values:
            return None
        return set(self.words("modifies")) | self.state_changes

    @property
    def observes(self) -> set[str] | None:
        return (
            set(self.words("observes")) if "observes" in self.values else None
        )

    @property
    def parallel(self) -> bool:
        """The framework's PARALLEL=yes admission check."""
        return (
            "modifies" in self.values
            and "observes" in self.values
            and not self.values["observes"].replace(" ", "")
            and not self.values["modifies"].replace(" ", "")
            and (self.start, self.end) == ("mounted", "mounted")
        )

    @property
    def hold_order(self) -> bool:
        return bool(self.values.get("fsck")) or (self.start, self.end) != (
            "mounted",
            "mounted",
        )


def _validate(header: Header) -> None:
    v = header.values
    errors = header.errors
    for key in v:
        if key.split(".", 1)[0] not in FIELDS:
            errors.append(f"unknown key {key!r}")
    summary = v.get("summary", "")
    if not summary:
        errors.append("no summary")
    if "`" in summary or "$" in summary:
        errors.append("` or $ in summary")
    for key, valid in (
        ("start", STATES),
        ("end", STATES),
        ("expect", {"pass", "must_fail", "should_fail"}),
        ("fsck", {"each", "last"}),
    ):
        if (value := v.get(key)) and value not in valid:
            errors.append(f"bad {key} {value!r}")
    for key, valid in (
        ("modifies", MODIFIES),
        ("observes", OBSERVES),
        ("fills", {"mdt", "ost"}),
    ):
        for value in header.words(key):
            if value not in valid:
                errors.append(f"bad {key} {value!r}")
    for value in header.words("keywords"):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,19}", value):
            errors.append(f"bad keyword {value!r}")
    for key, pattern in (
        ("duration", r"[1-9][0-9]*"),
        ("always_except", r"[A-Z]+-[0-9]+"),
    ):
        if (value := v.get(key)) and not re.fullmatch(pattern, value):
            errors.append(f"bad {key} {value!r}")
    if v.get("requires.nics") and header.start not in {"mounted", "unmounted"}:
        errors.append("nics needs servers started")


def parse(path: Path, text: str) -> tuple[dict[str, Header], list[str]]:
    fields, errors = flatten(text)
    funcs: list[str] = []
    helpers: list[str] = []
    for line in text.splitlines():
        if func := FUNCTION.match(line):
            (funcs if SUBTEST.fullmatch(func[1]) else helpers).append(func[1])
    defaults: dict[str, str] = {}
    overrides: dict[str, dict[str, str]] = {}
    for key, value in fields.items():
        # Bash read uses tab as IFS, trimming exterior tabs.
        value = value.strip("\t").replace(r"\n", "\n")
        if key.startswith("subtests."):
            test, _, subkey = key[len("subtests.") :].partition(".")
            if not re.fullmatch(r"[0-9A-Za-z_]+", test):
                errors.append(f"bad subtest name {test!r}")
                continue
            overrides.setdefault(test, {})[subkey or "summary"] = value
        else:
            defaults[key] = value
    if helpers:
        errors.append(
            f"rename helper(s) {' '.join('test_' + n for n in helpers)}"
        )
    if not overrides and len(funcs) == 1:
        overrides[funcs[0]] = {}
    if not overrides:
        errors.append(
            "test_NNN() each need a header" if funcs else "no subtests"
        )
    out = {}
    for test in dict.fromkeys([*overrides, *funcs]):
        own = overrides.get(test)
        values = {**defaults, **(own or {})}
        for key in MERGED:
            if own is not None and key in own and key in defaults:
                values[key] = f"{own[key]} {defaults[key]}"
        start = values.get("start") or "mounted"
        end = values.get("end") or (
            "stopped" if start == "formatted" else start
        )
        header = Header(path, values, start, end, list(errors))
        if own is None:
            header.errors.append(f"test_{test} not in header")
        if test not in funcs:
            header.errors.append(f"test_{test}() missing")
        _validate(header)
        out[test] = header
    return out, errors if not out else []


def read(tree: Path, suite: str) -> tuple[dict[str, Header], list[str]]:
    tests = tree / "lustre" / "tests"
    out: dict[str, Header] = {}
    errors: list[str] = []
    for path in sorted((tests / f"{suite}.d").glob("*.ltsh")):
        try:
            headers, problems = parse(path, path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        errors.extend(f"{path}: {problem}" for problem in problems)
        for test, header in headers.items():
            if test in out:
                out[test].errors.append(f"also in {path}")
            else:
                out[test] = header
    order: list[str] = []
    for script in (tests / f"{suite}.sh", tests / suite):
        if out and script.is_file():
            text = script.read_text(errors="replace")
            try:
                order = script_order(text)
            except ValueError as exc:
                errors.append(f"{script}: bad LTSH_ORDER: {exc}")
            if len(set(order)) != len(order) or any(
                not re.fullmatch(r"[0-9A-Za-z_]+", name) for name in order
            ):
                errors.append(f"{script}: bad or duplicate LTSH_ORDER entry")
            for line in text.splitlines():
                if (func := FUNCTION.match(line)) and func[1] in out:
                    out[func[1]].errors.append(f"also in {script}")
            break
    ranked = set(order)
    for name, header in out.items():
        if (ranked or not name[:1].isdigit()) and name not in ranked:
            header.errors.append("missing from LTSH_ORDER")
    return out, errors
