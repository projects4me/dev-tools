"""search and read_ranges against a real run folder (fixture.py): what they find and read, their caps, and the paths
they refuse. Run: python -m unittest discover -s tests (from dev-tools/search-mcp)"""

import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture import RunFolder, checkout  # noqa: E402
from lib import files, git, ranges, search as search_mod  # noqa: E402
from lib.ranges import read_ranges  # noqa: E402
from lib.root import PathRefused, Root  # noqa: E402
from lib.git import SearchError, pathspecs  # noqa: E402
from lib.search import search  # noqa: E402


class RootTest(unittest.TestCase):
    def setUp(self):
        self.run = RunFolder(self)
        self.root = Root(self.run.folder)

    def test_the_checkouts_are_the_git_folders_at_the_top(self):
        names = [name for name, _ in self.root.checkouts()]
        self.assertEqual(names, ["app", "tools"] if self.run.links else ["app"])

    def test_a_path_is_shown_from_the_run_folder_whether_named_relative_or_absolute(self):
        self.assertEqual(self.root.resolve("app/main.py")[0], "app/main.py")
        self.assertEqual(self.root.resolve(str(self.run.app / "main.py"))[0], "app/main.py")
        self.assertEqual(self.root.resolve("AGENTS.md")[0], "AGENTS.md")

    def test_dot_dot_and_paths_outside_are_refused(self):
        for path in ("../outside/secret.txt", "app/../../outside/secret.txt", str(self.run.outside / "secret.txt"),
                     ""):
            with self.subTest(path=path), self.assertRaises(PathRefused):
                self.root.resolve(path)

    def test_a_top_level_link_to_a_checkout_is_followed_but_a_link_out_of_a_checkout_is_not(self):
        if not self.run.links:
            self.skipTest("symlinks can't be made here")
        self.assertEqual(self.root.resolve("tools/talos/mcp.py")[0], "tools/talos/mcp.py")
        with self.assertRaisesRegex(PathRefused, "outside the run folder"):
            self.root.resolve("app/escape/secret.txt")


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.run = RunFolder(self)
        self.root = Root(self.run.folder)

    def test_finds_tracked_and_untracked_files_but_not_ignored_or_binary_ones(self):
        reply = search(self.root, "make_server")
        self.assertIn("app/main.py\n     4: def make_server(root):", reply)
        self.assertIn("app/new_file.py", reply)
        self.assertNotIn("local.env", reply)
        self.assertNotIn("image.bin", reply)
        if self.run.links:
            self.assertIn("tools/talos/mcp.py\n     1: def make_server():", reply)

    def test_a_regex_fixed_strings_and_ignore_case(self):
        self.assertIn("4: def make_server", search(self.root, r"def \w+_server\("))
        self.assertTrue(search(self.root, r"\w+_server\(", fixed_strings=True).startswith("No matches"))
        self.assertIn("4: def make_server", search(self.root, "DEF MAKE", ignore_case=True))

    def test_context_lines_are_marked_apart_from_matches(self):
        reply = search(self.root, "^line 10$", context=2, paths=["app/lib/*.py"])
        self.assertIn("     8- line 8\n     9- line 9\n    10: line 10\n    11- line 11\n    12- line 12", reply)

    def test_paths_limit_the_search(self):
        reply = search(self.root, "make_server", paths=["main.py"])
        self.assertIn("app/main.py", reply)
        self.assertNotIn("new_file.py", reply)
        self.assertNotIn("tools/", reply)
        self.assertIn("1 matching line in 1 file", reply)

    def test_globs_that_name_a_checkout_search_only_it(self):
        self.assertEqual(pathspecs(["app/lib/*.py", "*.md"], ["app", "tools"]),
                         {"app": [":(glob)lib/*.py", ":(glob)**/*.md"], "tools": [":(glob)**/*.md"]})
        self.assertEqual(pathspecs(["app"], ["app", "tools"]), {"app": [":(glob)**"]})
        self.assertEqual(pathspecs(None, ["app"]), {"app": []})
        for bad in (["../x"], ["/etc/*"], [""], [3]):
            with self.subTest(bad=bad), self.assertRaises(SearchError):
                pathspecs(bad, ["app"])

    def test_the_matches_are_capped_and_the_reply_says_so(self):
        with mock.patch.object(search_mod, "MAX_MATCHES", 5):
            reply = search(self.root, "^line", paths=["app/lib/util.py"])
        self.assertEqual(reply.count(": line"), 5)
        self.assertIn("only the first 5 are shown, there are more", reply)

    def test_a_bad_pattern_or_argument_is_a_clear_error(self):
        with self.assertRaises(SearchError):
            search(self.root, "(")
        with self.assertRaisesRegex(SearchError, "pattern is required"):
            search(self.root, "")
        with self.assertRaisesRegex(SearchError, "context"):
            search(self.root, "x", context=50)

    def test_a_git_without_perl_regexes_falls_back_to_extended_ones(self):
        seen = []

        def run(folder, args, limit, timeout):
            seen.append(args[0])
            if args[0] == "-P":
                raise SearchError("fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE")
            return [("main.py", 4, "def make_server(root):")], False
        with mock.patch.object(git, "_run", run):
            self.assertIn("4: def make_server", search(self.root, "make"))
        self.assertEqual(seen[:2], ["-P", "-E"])


class ReadRangesTest(unittest.TestCase):
    def setUp(self):
        self.run = RunFolder(self)
        self.root = Root(self.run.folder)

    def test_several_files_and_ranges_in_one_reply(self):
        reply = read_ranges(self.root, [{"path": "app/lib/util.py", "start": 3, "end": 4},
                                        {"path": "app/main.py"},
                                        {"path": "app/lib/util.py", "start": 29, "end": 99}])
        self.assertEqual(reply.splitlines()[:3], ["==> app/lib/util.py, lines 3-4 of 30 <==",
                                                  "     3\tline 3", "     4\tline 4"])
        self.assertIn("==> app/main.py, lines 1-5 of 5 <==\n     1\timport os", reply)
        self.assertIn("==> app/lib/util.py, lines 29-30 of 30 <==", reply)

    def test_a_bad_file_gets_its_own_line_and_the_others_are_read(self):
        reply = read_ranges(self.root, [{"path": "../outside/secret.txt"}, {"path": "app/missing.py"},
                                        {"path": "app/image.bin"}, {"path": "app"},
                                        {"path": "app/main.py", "start": 9}, {"path": "app/main.py", "end": 1}])
        self.assertIn("==> refused: ../outside/secret.txt: '..' is not allowed", reply)
        self.assertIn("==> app/missing.py: no such file <==", reply)
        self.assertIn("==> app/image.bin: is a binary file <==", reply)
        self.assertIn("==> app: is a folder <==", reply)
        self.assertIn("starts at line 9, but the file has 5 lines", reply)
        self.assertIn("     1\timport os", reply)
        self.assertNotIn("hunter2", reply)

    def test_the_reply_is_cut_at_the_cap_and_says_where(self):
        with mock.patch.object(ranges, "MAX_LINES", 4):
            reply = read_ranges(self.root, [{"path": "app/lib/util.py"}, {"path": "app/main.py"}])
        self.assertIn("lines 1-4 of 30", reply)
        self.assertNotIn("line 5\n", reply)
        self.assertIn("reached at line 5 of app/lib/util.py; not read: app/main.py", reply)

    def test_long_lines_are_clipped(self):
        (self.run.app / "long.txt").write_text("x" * (ranges.MAX_LINE + 10), encoding="utf-8")
        self.assertIn(f"[... line cut at {ranges.MAX_LINE} characters]",
                      read_ranges(self.root, [{"path": "app/long.txt"}]))

    def test_malformed_arguments_are_refused(self):
        for files in (None, [], [{"start": 1}], [{"path": "a", "start": 0}], [{"path": "a", "start": 5, "end": 2}],
                      [{"path": "a", "start": True}], [{"path": "a"}] * (ranges.MAX_FILES + 1)):
            with self.subTest(files=files), self.assertRaises(ValueError):
                read_ranges(self.root, files)


class LinesTest(unittest.TestCase):
    """Line numbers as git counts them, and never more of a file read than a reply can use."""

    def setUp(self):
        self.run = RunFolder(self)
        self.root = Root(self.run.folder)
        (self.run.app / "odd.txt").write_bytes("a\x0cb\u2028c\r\nneedle\n".encode("utf-8"))

    def test_only_newlines_end_a_line_so_search_and_read_agree_with_git(self):
        self.assertIn("     2: needle", search(self.root, "needle", paths=["app/odd.txt"]))
        self.assertIn("     2- needle", search(self.root, "^a", paths=["app/odd.txt"], context=1))
        reply = read_ranges(self.root, [{"path": "app/odd.txt"}])
        self.assertEqual(reply.split("\n")[1:], ["     1\ta\x0cb\u2028c", "     2\tneedle"])
        self.assertIn("lines 1-2 of 2", reply)

    def test_a_last_line_without_a_newline_counts(self):
        (self.run.app / "tail.txt").write_bytes(b"one\ntwo")
        self.assertEqual(files.read_lines(self.run.app / "tail.txt"), (["one", "two"], 2))
        self.assertEqual(files.read_lines(self.run.app / "tail.txt", 1), (["one"], 2))

    def test_only_the_lines_asked_for_are_kept_and_a_huge_file_is_not_counted(self):
        big = self.run.app / "big.txt"
        big.write_text("".join(f"row {n}\n" for n in range(1, 5001)), encoding="utf-8")
        self.assertEqual(files.read_lines(big, 3), (["row 1", "row 2", "row 3"], 5000))
        with mock.patch.object(files, "COUNT_BYTES", 1000), mock.patch.object(files, "CHUNK", 100):
            lines, total = files.read_lines(big, 2)
            self.assertIsNone(total)
            self.assertIn("lines 1-2 of a file too large to count",
                          read_ranges(self.root, [{"path": "app/big.txt", "end": 2}]))
        with mock.patch.object(ranges, "MAX_LINES", 3):
            reply = read_ranges(self.root, [{"path": "app/big.txt"}])
        self.assertIn("lines 1-3 of 5000", reply)
        self.assertIn("reached at line 4 of app/big.txt", reply)

    def test_a_very_long_line_is_kept_only_in_part(self):
        (self.run.app / "min.js").write_bytes(b"x" * (files.LINE_BYTES * 3) + b"\nnext\n")
        lines, total = files.read_lines(self.run.app / "min.js")
        self.assertEqual((len(lines[0]), lines[1], total), (files.LINE_BYTES, "next", 2))

    def test_a_fifo_is_refused_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("no FIFOs here")
        os.mkfifo(self.run.app / "pipe")
        self.assertIn("==> app/pipe: is not a regular file <==", read_ranges(self.root, [{"path": "app/pipe"}]))


class TimeoutTest(unittest.TestCase):
    def test_a_search_that_runs_too_long_is_stopped_with_a_clear_error(self):
        run = RunFolder(self)
        slow = run.folder.parent / "slow_git.py"
        slow.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
        began = time.monotonic()
        with mock.patch.object(git, "GIT", [sys.executable, str(slow)]), \
                mock.patch.object(search_mod, "SEARCH_SECONDS", 1):
            with self.assertRaisesRegex(SearchError, "timed out after 1 s: narrow the pattern or the paths"):
                search(Root(run.folder), "x")
        self.assertLess(time.monotonic() - began, 20)


class TalosFilesTest(unittest.TestCase):
    def test_the_agents_folder_is_neither_searched_nor_read_when_the_run_folder_is_a_checkout(self):
        run = RunFolder(self)
        folder = checkout(run.folder.parent / "repo", {"code.py": "needle = 1\n",
                                                       ".agents/talos-guard.json": "needle\n"})
        root = Root(folder)
        reply = search(root, "needle")
        self.assertIn("code.py", reply)
        self.assertNotIn(".agents", reply)
        self.assertIn("refused: .agents/talos-guard.json", read_ranges(root, [{"path": ".agents/talos-guard.json"}]))


if __name__ == "__main__":
    unittest.main()
