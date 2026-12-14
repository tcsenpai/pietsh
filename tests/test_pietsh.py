"""End-to-end tests for `pietsh` (raw and Mondrian paintings + launcher)."""

from __future__ import annotations

import base64
import hashlib
import io
import subprocess
import unittest
from pathlib import Path

from pietlib.host import run_host

ROOT = Path(__file__).resolve().parents[1]
PIETSH_RAW = ROOT / "pietsh.png"
PIETSH_ART = ROOT / "pietsh_art.png"
PIETSH_BIN = ROOT / "pietsh"


class TestPietsh(unittest.TestCase):
    def _run_session(self, png: Path, script: str, cwd: str | None = None) -> tuple[int, str, str]:
        out_buf = io.BytesIO()
        err_buf = io.BytesIO()
        rc = run_host(
            ["npiet", "-q", str(png)],
            cwd=cwd or str(ROOT),
            stdin_text=io.StringIO(script),
            stdout_bin=out_buf,
            stderr_bin=err_buf,
            interactive=False,
        )
        return rc, out_buf.getvalue().decode("utf-8"), err_buf.getvalue().decode("utf-8")

    def _assert_full_session(self, png: Path) -> None:
        script = "\n".join(
            [
                "# leading comment ignored",
                "set greet hello_piet",
                "set num 42",
                "vars",
                "echo $greet $num rc=$? cmds=$# # trailing comment",
                "calc 48 g 18",
                "calc -10 + 37",
                "calc 2 ^ 10",
                "hex 3735928559",
                "b64 Man",
                "b64 Ma",
                "b64 M",
                "sha256 abc",
                "sha256 $greet",
                "time",
                "rand 8",
                "printf 'OS_ENV=%s\\n' \"$greet\"",
                "echo alpha beta gamma | tr ' ' '\\n' | wc -l | tr -d ' '",
                "cd /tmp",
                "pwd",
                "false",
                "echo after_false=$?",
                "unset greet",
                "echo after_unset=[$greet]",
                "exit",
            ]
        ) + "\n"

        rc, out, err = self._run_session(png, script)
        self.assertEqual(rc, 0, f"stderr={err!r}\nstdout={out!r}")

        self.assertIn("greet=hello_piet\n", out)
        self.assertIn("num=42\n", out)
        self.assertIn("hello_piet 42 rc=0 cmds=3\n", out)
        self.assertIn("$ 6\n", out)
        self.assertIn("$ 27\n", out)
        self.assertIn("$ 1024\n", out)
        self.assertIn("deadbeef\n", out)
        self.assertIn(base64.b64encode(b"Man").decode() + "\n", out)
        self.assertIn(base64.b64encode(b"Ma").decode() + "\n", out)
        self.assertIn(base64.b64encode(b"M").decode() + "\n", out)
        self.assertIn(hashlib.sha256(b"abc").hexdigest() + "\n", out)
        self.assertIn(hashlib.sha256(b"hello_piet").hexdigest() + "\n", out)
        self.assertIn("OS_ENV=hello_piet\n", out)
        self.assertIn("$ 3\n", out)
        self.assertTrue("/tmp\n" in out, out)
        self.assertIn("[1]$ ", out)
        self.assertIn("after_false=1\n", out)
        self.assertIn("after_unset=[]\n", out)
        self.assertIn("bye!\n", out)

    def test_pietsh_raw_painting(self) -> None:
        self._assert_full_session(PIETSH_RAW)

    def test_pietsh_mondrian_painting_matches_raw(self) -> None:
        self._assert_full_session(PIETSH_ART)

    def test_pietsh_launcher_eof_exit(self) -> None:
        res = subprocess.run(
            [str(PIETSH_BIN)],
            input="echo via_launcher\n",
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        self.assertIn("via_launcher\n", res.stdout)
        self.assertIn("bye!\n", res.stdout)


if __name__ == "__main__":
    unittest.main()
