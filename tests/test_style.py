"""Run with: python -m unittest discover -s tests"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import config, style  # noqa: E402

# Checker output of a Makefile run (indented by the test set, pseudo-tty line ends).
TAGGED = """stylecheck -o prog main.c options.c list.c
    options.c:38:14: warning: [Tool] [Major] nested if statement at depth 3 (C-C1)\r
       38 |         else if (!is_valid(option))\r
          |              ^\r
    options.c:40:14: warning: [Tool] [Major] nested if statement at depth 4 (C-C1)\r
       40 |         else if (count == limit)\r
          |              ^\r
    2 warnings generated.\r
"""


@mock.patch.object(config, "STYLE_TOOLS", ("stylecheck",))
def collect(text):
    c = style.Collector()
    for line in text.splitlines():
        c.feed(line.rstrip("\r"))
    return c


class Tagged(unittest.TestCase):
    def test_full_output(self):
        c = collect(TAGGED)
        self.assertEqual(c.counts, {"major": 2, "minor": 0, "info": 0})
        self.assertEqual(c.items[0], {"file": "options.c", "line": 38, "col": 14, "sev": "major", "rule": "C-C1",
                                      "msg": "nested if statement at depth 3"})

    def test_same_warning_printed_by_several_builds_counts_once(self):
        c = collect(TAGGED * 3)
        self.assertEqual(c.counts["major"], 2)

    def test_checker_ran_without_findings_is_a_clean_result(self):
        c = collect("stylecheck -o prog a.c b.c\n")
        self.assertTrue(c.checked)
        self.assertEqual(c.counts, {"major": 0, "minor": 0, "info": 0})

    def test_no_checker_means_no_result(self):
        c = collect("gcc -o prog a.c\na.c:3:1: warning: unused variable 'x' [-Wunused-variable]\nmake: stylecheckish\n")
        self.assertFalse(c.checked)

    def test_severities(self):
        c = collect("a.c:1:1: warning: [Tool] [Minor] too long (C-F3)\na.c:2:1: warning: [Tool] [Info] note (C-A3)\n"
                    "a.c:3:1: warning: [Tool] [Major] bad (C-G1)\n")
        self.assertEqual(c.counts, {"major": 1, "minor": 1, "info": 1})
        self.assertEqual([v["sev"] for v in c.items], ["major", "minor", "info"])


class Other(unittest.TestCase):
    def test_short_format(self):
        c = collect("./src/main.c:12: MAJOR:C-F3 # too long\n./a.c:3: MINOR:C-L2\n")
        self.assertEqual(c.counts, {"major": 1, "minor": 1, "info": 0})
        self.assertEqual(c.items[0]["file"], "src/main.c")

    def test_plain_clang_diagnostic_with_rule(self):
        c = collect("main.c:4:1: warning: function too long [C-F4]\nmain.c:9:1: error: forbidden (C-G1)\n")
        self.assertEqual(c.counts, {"major": 1, "minor": 1, "info": 0})

    def test_ordinary_output_ignored(self):
        c = collect("warning: something\nINFO: all good\nC-3PO says hi\ntests/a.c:1:1: note: C-F1\n")
        self.assertFalse(c.checked)


if __name__ == "__main__":
    unittest.main()


class Step(unittest.TestCase):
    """The dedicated style step: its raw output goes through a LineSink into the same Collector."""

    def test_sink_handles_chunks_cut_anywhere(self):
        c = style.Collector()
        sink = style.LineSink(c)
        data = ("a.c:1:1: warning: [Tool] [Major] x (C-C1)\r\n" "b.c:2:2: warning: [Tool] [Info] y (C-A3)").encode()
        for i in range(0, len(data), 7):
            sink.write(data[i:i + 7])
        sink.close()
        self.assertEqual(c.counts, {"major": 1, "minor": 0, "info": 1})

    def test_missing_checker_detected(self):
        self.assertTrue(style.missing_checker(127, ""))
        self.assertTrue(style.missing_checker(0, "sh: 1: stylecheck: not found\n"))
        self.assertFalse(style.missing_checker(1, "a.c:1:1: error: 'x.h' file not found"))
        self.assertFalse(style.missing_checker(0, ""))

    def test_missing_checker_behind_xargs(self):
        self.assertTrue(style.missing_checker(123, "xargs: stylecheck: No such file or directory\n"))

    def test_no_tool_configured(self):
        with mock.patch.object(config, "STYLE_TOOLS", ()):
            self.assertFalse(style.names_a_tool("stylecheck -o prog a.c"))

    def test_text_in_parentheses_is_not_a_rule(self):
        self.assertIsNone(style.parse_line("a.c:1:1: warning: invalid character (UTF-8)"))
