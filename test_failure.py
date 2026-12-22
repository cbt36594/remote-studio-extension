"""Read-only execution snapshots; never contact or interrupt a real service."""
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).parent))
import history

class FailureTests(unittest.TestCase):
    def test_explicit_error_before_summary(self):
        job = dict(id="own", service="comfyui", state="running", percent=90, sampling={"value":9})
        row = dict(status=dict(status_str="running", completed=False, messages=[
            ["execution_start", dict(timestamp=1700000000000)],
            ["execution_error", dict(timestamp=1700000040000, exception_message="CUDA out of memory")]]))
        result = history.completed(job, row)
        self.assertEqual((result["state"], result["message"], result["computer_elapsed"], result["finished_at"]),
                         ("error", "CUDA out of memory", 40, 1700000040))
        self.assertNotIn("sampling", result)
        self.assertNotIn("percent", result)

    def test_interruption_is_not_attributed_to_user(self):
        result = history.completed(dict(id="own", service="comfyui", state="running"),
            dict(status=dict(messages=[["execution_interrupted", dict(timestamp=1700000040000)]])))
        self.assertEqual(result["state"], "cancelled")
        self.assertIn("中斷", result["message"])

    def test_toybox_error_wins_over_offline(self):
        job = dict(id="own", service="toybox", state="running")
        result = history.completed(job, dict(status="error", error="backend exited", elapsed=40,
            finished_at=1700000040, progress=dict(stage="offline")))
        self.assertEqual((result["state"], result["message"], result["computer_elapsed"], result["finished_at"]),
                         ("error", "backend exited", 40, 1700000040))
        for row in ({}, dict(status="running", progress=dict(stage="offline")), dict(status="running")):
            self.assertIsNone(history.completed(job, row))

    def test_error_summary_has_default_message_and_end(self):
        result = history.completed(dict(id="own", service="comfyui", state="running", message="生成中"),
                                   dict(status=dict(status_str="error")))
        self.assertEqual(result["message"], "工作流執行失敗")
        self.assertGreater(result["finished_at"], 0)

if __name__ == "__main__":
    unittest.main()
