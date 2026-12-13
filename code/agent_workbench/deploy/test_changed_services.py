"""Verify release selection using real Git trees, including deleted paths."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLASSIFIER = Path(__file__).with_name("changed-services.py").resolve()


class ChangedServicesTest(unittest.TestCase):
    def test_changed_paths_from_workbench_subdirectory(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            workbench = repo / "code/agent_workbench"
            workbench.mkdir(parents=True)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

            def write(path):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("sample\n", encoding="utf-8")

            def checkpoint(message, expected):
                nonlocal base
                git("add", "--all")
                tip = git("write-tree")
                result = subprocess.check_output(
                    [sys.executable, CLASSIFIER, base, tip], cwd=workbench, text=True,
                )
                self.assertEqual(result.splitlines(), [expected], message)
                base = tip

            git("init", "-q")
            base = git("write-tree")
            checkpoint("empty diff", "none")

            write(repo / ".github/workflows/workbench-web.yml")
            write(workbench / "deploy/apply-release.sh")
            write(workbench / "web/README.md")
            checkpoint("only workflow, deploy and documentation", "none")

            asset = workbench / "web/public/nested/sample document.md"
            write(asset)
            checkpoint("public Markdown served by Nginx", "web")

            sample = repo / "code/stage6/engineering_docs_rag/sample_docs/quickstart.md"
            sample.parent.mkdir(parents=True)
            asset.rename(sample)
            checkpoint("rename from web asset to API sample", "both")

            sample.unlink()
            checkpoint("delete API sample", "api")
            media = workbench / "api/public_samples/ops-gateway-topology.png"
            write(media)
            checkpoint("add public image", "api")
            media.rename(media.with_name("maintenance-notice.wav"))
            checkpoint("rename public media", "api")
            media.with_name("maintenance-notice.wav").unlink()
            checkpoint("delete public audio", "api")
            write(repo / "code/stage8/incident_change_review_agent/test_incident_graph.py")
            checkpoint("API test", "api")

            write(workbench / "compose.yaml")
            checkpoint("shared runtime configuration", "both")
