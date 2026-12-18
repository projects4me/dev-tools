"""The workspace's Claude agents as agy subagents in a run folder's .agents/agents/ (adt-5850)."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import agy_agents, agy_workspace, config  # noqa: E402

SERVERS = {"gaia": {"type": "stdio", "command": "python3", "args": ["/rt/gaia-mcp/server.py"]}}


class AgentsTest(unittest.TestCase):
    """The workspace's Claude agents as agy subagents, so agy calls them with invoke_subagent (adt-5850)."""
    REVIEWER = ("---\nname: design-reviewer\ndescription: Reviews a diff - layering, SOLID; returns findings: only.\n"
                "tools: Bash, Read, Grep, Glob\nmodel: sonnet\n---\n\nYou review a change. You do not edit files.\n")

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.folder = Path(self.dir.name)
        self.source = self.folder / ".claude" / "agents"
        self.source.mkdir(parents=True)
        (self.source / "design-reviewer.md").write_text(self.REVIEWER, encoding="utf-8")

    def prepare(self):
        agy_workspace.prepare(self.folder, self.folder, self.folder / "rt", SERVERS)

    def agent(self, name):
        return (self.folder / ".agents" / "agents" / name).read_text(encoding="utf-8")

    def test_a_claude_agent_becomes_a_read_only_agy_subagent(self):
        self.prepare()
        self.assertEqual(self.agent("design-reviewer.md"),
                         '---\nname: "design-reviewer"\n'
                         'description: "Reviews a diff - layering, SOLID; returns findings: only."\n'
                         'subagent: true\nmainAgent: false\ntools: [read_file, run_command]\n---\n\n'
                         'You review a change. You do not edit files.\n')

    def test_the_tools_map_to_agys_and_unknown_ones_are_dropped(self):
        self.assertEqual(agy_agents.agent_tools("Read, Grep, Glob"), ["read_file"])
        self.assertEqual(agy_agents.agent_tools("[Bash, Edit, Write, MultiEdit, WebFetch, Skill]"),
                         ["edit_file", "write_file", "run_command", "search_web"])
        self.assertEqual(agy_agents.agent_tools(None), list(agy_agents.ALL_TOOLS))

    def test_scoped_tools_split_outside_their_parentheses(self):
        self.assertEqual(agy_agents.agent_tools("Bash(git diff:*, git log:*), Read, WebFetch(domain:x.org)"),
                         ["read_file", "run_command", "search_web"])

    def test_a_block_list_of_tools(self):
        text = "---\nname: r\ndescription: d\ntools:\n  - Read\n  - 'Bash(git diff:*)'\nmodel: haiku\n---\nbody\n"
        self.assertIn("tools: [read_file, run_command]\n", agy_agents.translate_agent(text, "r")[1])

    def test_tools_of_which_none_maps_are_read_only_not_empty(self):
        self.assertEqual(agy_agents.agent_tools("Skill, TodoWrite"), ["read_file"])
        self.assertEqual(agy_agents.agent_tools([]), ["read_file"])

    def test_a_block_scalar_is_refused(self):
        (self.source / "folded.md").write_text("---\nname: folded\ndescription: >\n  long text\n---\nbody\n",
                                               encoding="utf-8")
        with self.assertRaisesRegex(config.TalosError, "folded.md.*description.*block scalar"):
            self.prepare()

    def test_two_agents_with_one_name_are_refused(self):
        (self.source / "other.md").write_text("---\nname: design-reviewer\ndescription: d\n---\nbody\n",
                                              encoding="utf-8")
        with self.assertRaisesRegex(config.TalosError, "design-reviewer.md and other.md"):
            self.prepare()

    def test_a_prefixed_name_colliding_is_refused(self):
        for stem, name in (("claude-research", "claude-research"), ("research", "research")):
            (self.source / f"{stem}.md").write_text(f"---\nname: {name}\ndescription: d\n---\nb\n",
                                                    encoding="utf-8")
        with self.assertRaisesRegex(config.TalosError, "'claude-research'"):
            self.prepare()

    def test_a_name_agy_has_built_in_is_prefixed(self):
        (self.source / "research.md").write_text("---\nname: research\ndescription: d\ntools: Read\n---\nbody\n",
                                                 encoding="utf-8")
        self.prepare()
        self.assertIn('name: "claude-research"\n', self.agent("research.md"))

    def test_an_agent_without_frontmatter_is_named_after_its_file(self):
        (self.source / "helper.md").write_text("Just help.\n", encoding="utf-8")
        self.prepare()
        text = self.agent("helper.md")
        self.assertIn('name: "helper"\n', text)
        self.assertIn('description: "helper"\n', text)
        self.assertTrue(text.endswith("---\nJust help.\n"))

    def test_a_second_run_replaces_the_last_runs_agents(self):
        self.prepare()
        (self.source / "design-reviewer.md").unlink()
        self.prepare()
        self.assertEqual(list((self.folder / ".agents" / "agents").iterdir()), [])

    def test_a_workspace_without_agents_writes_none(self):
        bare = self.folder / "bare"
        bare.mkdir()
        agy_workspace.prepare(bare, bare, bare / "rt", SERVERS)
        self.assertFalse((bare / ".agents" / "agents").exists())


if __name__ == "__main__":
    unittest.main()
