"""Exercise the production build wrapper with deterministic CLI exit codes."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


class BuildTest(unittest.TestCase):
    def run_build(self, diagnostic, *, recover):
        with TemporaryDirectory() as temp:
            tool = Path(temp, "docker")
            tool.write_text("""#!/bin/bash
[[ $1 == build && $* == *Dockerfile.local* && $* == *rj:test* ]] || exit 2
echo invocation >> "$RECORD"
if [[ $RECOVER == yes && $(wc -l < "$RECORD") -eq 2 ]]; then exit 0; fi
echo "45 | >>> RUN clojure -X:deps prep" >&2
echo "$DIAGNOSTIC" >&2
exit 1
""")
            tool.chmod(0o700)
            delay = Path(temp, "sleep")
            delay.write_text("#!/bin/bash\nexit 0\n")
            delay.chmod(0o700)
            record = Path(temp, "commands")
            env = dict(
                os.environ,
                PATH=temp + os.pathsep + os.environ["PATH"],
                RECORD=str(record),
                RECOVER="yes" if recover else "no",
                DIAGNOSTIC=diagnostic,
            )
            run = subprocess.run(
                ["bash", ".github/scripts/rj_quality/build-image.sh", "-t", "rj:test"],
                env=env,
                capture_output=True,
                text=True,
            )
            return run.returncode, len(record.read_text().splitlines()), run.stdout

    def test_transient_download_must_eventually_succeed(self):
        for recovered in (False, True):
            status, calls, output = self.run_build(
                "Could not transfer artifact, status code: 429", recover=recovered
            )
            self.assertEqual(calls, 2)
            self.assertEqual(status, 0 if recovered else 1)
            self.assertIn("::warning::Transient artifact download failure in classpath", output)

    def test_compiler_error_does_not_retry_or_disclose_details_in_annotations(self):
        status, calls, output = self.run_build("private compilation detail", recover=True)
        self.assertEqual((status, calls), (1, 1))
        self.assertEqual(
            [line for line in output.splitlines() if line.startswith("::")],
            ["::error::Production image build failed in classpath on attempt 1"],
        )
