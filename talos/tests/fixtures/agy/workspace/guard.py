"""The PreToolUse hook used to record agy's hook input: appends each payload to the file named by argv[1] and
denies any tool call that mentions "forbidden"."""

import json
import sys

payload = json.load(sys.stdin)
with open(sys.argv[1], "a", encoding="utf-8") as f:
    f.write(json.dumps(payload) + "\n")
if "forbidden" in json.dumps(payload.get("toolCall", {})):
    print(json.dumps({"decision": "deny", "reason": "Talos guard: forbidden path"}))
else:
    print("{}")
