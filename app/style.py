"""Coding-style violations found in a build log.

Understood (anything else is ignored), where a rule id looks like C-F3:
  tagged     file.c:38:14: warning: [Tool] [Major] message (C-F3)
  short      ./file.c:12: MAJOR:C-F3 # message
  other      file.c:4:1: warning: message [C-F3]     (a rule id on a compiler diagnostic)

The checker itself is chosen by the server (AGORA_STYLE_COMMAND) or by each job.

A violation is identified by (file, line, column, rule): a Makefile that rebuilds several times prints
the same warning each time and it is still counted once.
A build whose log shows the checker running (even with nothing to report) has a style result of 0/0/0,
so a clean repository shows a clean score instead of a blank.
"""
import re
from functools import lru_cache

from . import config

SEVERITIES = ("major", "minor", "info")
MAX_ITEMS = 300      # stored per build
MAX_TRACKED = 5000   # distinct violations counted per build

RULE = r"[A-Z]{1,4}-[A-Z]\d+"
TAGGED = re.compile(
    r"^\s*(?P<file>[^\s:][^:]*):(?P<line>\d+):(?P<col>\d+):\s*(?:warning|error):\s*"
    r"(?:\[[^\]]*\]\s*)?\[(?P<sev>Major|Minor|Info)\]\s*(?P<msg>.*?)\s*\((?P<rule>" + RULE + r")\)\s*$")
SHORT = re.compile(
    r"^\s*(?P<file>[^\s:][^:]*):(?P<line>\d+):\s*(?P<sev>MAJOR|MINOR|INFO)\s*:\s*(?P<rule>" + RULE + r")\s*(?:#\s*(?P<msg>.*?))?\s*$")
GENERIC = re.compile(
    r"^\s*(?P<file>[^\s:][^:]*):(?P<line>\d+):(?:(?P<col>\d+):)?\s*(?P<kind>warning|error):\s*(?P<msg>.*?)\s*"
    r"\[?\(?(?P<rule>" + RULE + r")\)?\]?\s*$")


@lru_cache(maxsize=8)
def _tool_run(tools: tuple[str, ...]) -> re.Pattern:
    return re.compile(r"(?:^|[\s;&|/])(?:" + "|".join(map(re.escape, tools)) + r")(?:\s|$)")


def names_a_tool(text: str) -> bool:
    """True when a line of a test log calls one of AGORA_STYLE_TOOLS, e.g. in an echoed make command."""
    return bool(config.STYLE_TOOLS and _tool_run(config.STYLE_TOOLS).search(text))


def parse_line(text: str) -> dict | None:
    if m := TAGGED.match(text):
        sev = m["sev"].lower()
    elif m := SHORT.match(text):
        sev = m["sev"].lower()
    elif m := GENERIC.match(text):
        sev = "major" if m["kind"] == "error" else "minor"
    else:
        return None
    g = m.groupdict()
    return {"file": g["file"].removeprefix("./"), "line": int(g["line"]), "col": int(g.get("col") or 0),
            "sev": sev, "rule": g["rule"], "msg": (g.get("msg") or "")[:200]}


class Collector:
    def __init__(self) -> None:
        self.checked = False
        self.error: str | None = None   # set when the dedicated style step could not run
        self._seen: dict[tuple, dict] = {}

    def feed(self, text: str) -> None:
        v = parse_line(text)
        if v:
            self.checked = True
            if len(self._seen) < MAX_TRACKED:
                self._seen.setdefault((v["file"], v["line"], v["col"], v["rule"]), v)
        elif not self.checked and names_a_tool(text):
            self.checked = True

    @property
    def counts(self) -> dict:
        c = dict.fromkeys(SEVERITIES, 0)
        for v in self._seen.values():
            c[v["sev"]] += 1
        return c

    @property
    def items(self) -> list[dict]:
        order = {s: i for i, s in enumerate(SEVERITIES)}
        return sorted(self._seen.values(), key=lambda v: (order[v["sev"]], v["file"], v["line"], v["col"]))[:MAX_ITEMS]


class LineSink:
    """Receives the raw output of the style step: feeds a Collector line by line, keeps the tail for diagnosis."""

    def __init__(self, collector: Collector) -> None:
        self.collector = collector
        self._buf = ""
        self.tail = ""

    def write(self, data: bytes) -> None:
        text = ANSI.sub("", data.decode(errors="replace"))
        self.tail = (self.tail + text)[-2000:]
        self._buf += text
        *lines, self._buf = self._buf.split("\n")
        for line in lines:
            self.collector.feed(line.rstrip("\r"))

    def close(self) -> None:
        if self._buf:
            self.collector.feed(self._buf.rstrip("\r"))
            self._buf = ""


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


NOT_STARTED = re.compile(r"^(?:\S*/)?(?:sh|bash|env|xargs): .*(?:not found|No such file or directory)\s*$", re.M)


def missing_checker(rc: int | None, tail: str) -> bool:
    """True when the command could not even start the checker (not installed in the image)."""
    return rc == 127 or bool(NOT_STARTED.search(tail))
