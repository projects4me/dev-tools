"""A run folder like Talos lays out, in a temp dir: `app/` a git checkout in the folder, `tools` a link to a checkout
outside it (as dev-tools links to the runtime copy; left out where links can't be made), and `outside/` a folder next
to the run folder that nothing may read."""

import os
import subprocess
import tempfile
from pathlib import Path


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, stdin=subprocess.DEVNULL)


def checkout(folder, files):
    folder.mkdir(parents=True)
    git(folder, "init", "-q")
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text) if isinstance(text, bytes) else path.write_text(text, encoding="utf-8")
    git(folder, "add", "-A")
    return folder


class RunFolder:
    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        base = Path(os.path.realpath(tmp.name))
        self.outside = base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("password = hunter2\n", encoding="utf-8")
        self.folder = base / "run"
        self.app = checkout(self.folder / "app", {
            "main.py": "import os\n\n\ndef make_server(root):\n    return root\n",
            "lib/util.py": "".join(f"line {n}\n" for n in range(1, 31)),
            "image.bin": b"\x89PNG\0\0make_server\n",
            ".gitignore": "*.env\n",
            "local.env": "TOKEN=make_server\n",
        })
        (self.app / "new_file.py").write_text("make_server()  # untracked, not ignored\n", encoding="utf-8")
        (self.folder / "AGENTS.md").write_text("# Agent instructions\n", encoding="utf-8")
        tools = checkout(base / "runtime", {"talos/mcp.py": "def make_server():\n    pass\n"})
        self.links = _link(tools, self.folder / "tools") and _link(self.outside, self.app / "escape")


def _link(target, where):
    try:
        os.symlink(target, where, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    return True
