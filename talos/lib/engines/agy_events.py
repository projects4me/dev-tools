"""agy stream-json events for ideas runs: the line parser and agy's tool vocabulary (fixtures: tests/fixtures/agy)."""
import json

from .. import agy_permissions
from ..ideas.steps import describe

FILE_TOOLS = ("read_file", "view_file", "list_dir", "find_by_name", "grep_search")   # agy's own read and find tools


def agy_tool(name, params):
    """(Claude tool name, args) for an agy tool step, so describe() words it. Unknown tools keep their own name."""
    params = params or {}
    if name == "run_command":
        return "Bash", {"command": params.get("CommandLine", "")}
    if name in ("view_file", "read_file"):
        return "Read", {"file_path": params.get("AbsolutePath") or params.get("Path") or ""}
    if name == "grep_search":
        return "Grep", {"pattern": params.get("Query") or params.get("Pattern") or "",
                        "path": params.get("SearchPath") or params.get("Path")}
    if name == "find_by_name":
        return "Glob", {"pattern": params.get("Pattern", ""), "path": params.get("SearchDirectory")}
    if name in ("replace_file_content", "multi_replace_file_content", "write_to_file", "write_file"):
        return "Edit", {}
    if name == "call_mcp_tool":
        server, tool = params.get("ServerName") or "", params.get("ToolName") or ""
        args = params.get("Arguments")
        return f"mcp__{server}__{tool}", args if isinstance(args, dict) else {}
    return name, {}


class AgyEvents:
    """The progress events for one agy `--output-format stream-json` run (fixtures: tests/fixtures/agy). It keeps
    state, so each run needs its own. An agent_response step streams text_delta pieces (ACTIVE, then the last one on
    DONE); a tool step is announced ACTIVE with tool_info.parameters before it runs and ends DONE or ERROR."""

    def __init__(self):
        self.reply = None       # step_index of the agent_response in progress
        self.text = {}          # step_index -> its text so far
        self.announced = set()  # tool step indexes already shown
        self.last_step = None   # the last tool step of the main agent, worded: a hint at what a refusal stopped
        self.tool_lines = []    # every tool step line, subagents' too: agy_permissions.denied_steps reads them

    def events(self, raw):
        if raw.get("event") == "result":
            result = raw.get("result") or {}
            refused = agy_permissions.denied_steps("\n".join(self.tool_lines + [json.dumps(raw)]))
            status = result.get("status")
            return [{"type": "result", "text": result.get("response") or result.get("error") or "",
                     "session_id": result.get("conversation_id"), "cost": None, "turns": result.get("num_turns"),
                     "is_error": status != "SUCCESS",
                     "subtype": "success" if status == "SUCCESS" else result.get("finished_reason") or "error",
                     "denied": [str(d.get("display_name") or d.get("action") or "a tool") if isinstance(d, dict)
                                else "a tool" for d in result.get("denied_actions") or []],
                     "refused_steps": refused, "last_step": self.last_step}]
        update = raw.get("step_update") if raw.get("event") == "step_update" else None
        if isinstance(update, dict) and update.get("step_type") == "tool":
            self.tool_lines.append(json.dumps(raw))
        if not update or update.get("subagent_info"):
            return []
        index, kind = update.get("step_index"), update.get("step_type")
        if kind == "agent_response":
            return self._reply(update, index)
        if kind == "tool" and index not in self.announced:
            self.announced.add(index)
            info = update.get("tool_info") or {}
            name = update.get("tool_name") or info.get("name") or ""
            self.last_step = describe(*agy_tool(name, info.get("parameters")))
            return [{"type": "step", "text": self.last_step}]
        return []

    def _reply(self, update, index):
        out = []
        if index != self.reply:
            self.reply = index
            out.append({"type": "turn"})
        piece = update.get("text_delta") or ""
        if piece:
            self.text[index] = self.text.get(index, "") + piece
            out.append({"type": "text", "text": piece})
        if update.get("state") == "DONE" and self.text.get(index):
            out.append({"type": "said", "message": f"{update.get('conversation_id')}:{index}",
                        "text": self.text.pop(index)})
        return out
