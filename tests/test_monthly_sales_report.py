"""Who send_monthly_sales_report.py emails, and when it refuses.

Fixtures are fake (no real addresses or sales). Resend is mocked; nothing leaves the machine.

Run with:
    python3 -m unittest tests/test_monthly_sales_report.py -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

TMP = tempfile.TemporaryDirectory()
os.environ["MONTHLY_REPORT_STATE_DIR"] = str(Path(TMP.name) / "state")
os.environ["RESEND_API_KEY"] = "test-key"

import send_monthly_sales_report as report  # noqa: E402

CLIENT = ["client@example.com"]
CC = ["ballbox@example.com"]


def write_fixtures(base: Path) -> Path:
    (base / "data").mkdir(parents=True, exist_ok=True)
    (base / "data" / "ops.json").write_text(json.dumps({"operations": []}))
    (base / "mapping.json").write_text(json.dumps({"machines": {}}))
    (base / "machines.json").write_text(json.dumps([]))
    config = {
        "enabled": True,
        "recipient_emails": CLIENT,
        "client_send_cc_emails": CC,
        "operations_path": str(base / "data" / "ops.json"),
        "inventory_path": str(base / "missing-inventory.json"),
        "mapping_path": str(base / "mapping.json"),
        "machines_path": str(base / "machines.json"),
        "preview_path": str(base / "preview.html"),
    }
    path = base / "config.json"
    path.write_text(json.dumps(config))
    return path


class MonthlySalesReportRecipients(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(dir=TMP.name))
        self.config = write_fixtures(self.base)
        report.SENT_LOG_PATH.unlink(missing_ok=True)

    def run_main(self, *extra):
        argv = ["send_monthly_sales_report.py", "--config", str(self.config), "--month", "2026-10", *extra]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(report, "send_telegram"), \
             mock.patch.object(report.requests, "post") as post, \
             mock.patch("builtins.print"):
            post.return_value.json.return_value = {"id": "resend-test-id"}
            try:
                code = report.main()
            except SystemExit as exc:
                code = exc.code
        return code, [(call.kwargs["json"]["to"], call.kwargs["json"].get("cc")) for call in post.call_args_list]

    def test_dry_run_sends_nothing(self):
        code, sent_to = self.run_main("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(sent_to, [])

    def test_sends_to_the_client_with_ballbox_in_cc(self):
        code, sent_to = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(sent_to, [(CLIENT, CC)])
        self.assertTrue(report.SENT_LOG_PATH.exists())

    def test_cc_env_adds_to_the_config_list(self):
        with mock.patch.dict(os.environ, {"MONTHLY_REPORT_CC_EMAILS": "extra@example.com, ballbox@example.com"}):
            code, sent_to = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(sent_to, [(CLIENT, [*CC, "extra@example.com"])])

    def test_not_twice_unless_forced(self):
        self.run_main()
        code, sent_to = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(sent_to, [])
        code, sent_to = self.run_main("--force")
        self.assertEqual(code, 0)
        self.assertEqual(sent_to, [(CLIENT, CC)])

if __name__ == "__main__":
    unittest.main()
