"""Who send_monthly_sales_report.py emails, what each one sees, and when it refuses.

Recipients come from the Ballbox admin (whoever has access to each machine). Fixtures are fake
(no real addresses or sales). Ballbox and Resend are mocked; nothing leaves the machine.

Run with:
    python3 tests/test_monthly_sales_report.py -v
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
os.environ["BALLBOX_MACHINE_DATA_SHARED_SECRET"] = "test-secret"

import send_monthly_sales_report as report  # noqa: E402

CC = ["ballbox@example.com"]
ACCESS = {"m1": ["ana@club.example", "noe@lessee.example"], "m2": ["noe@lessee.example"], "m3": ["other@else.example"]}
TURNED_OFF = {"m2": ["quiet@lessee.example"]}


def write_fixtures(base: Path) -> Path:
    (base / "data").mkdir(parents=True, exist_ok=True)
    ops = [{"_id": f"op{i}", "monto": 1000, "fecha": "2026-10-05T15:00:00Z", "estacion": {"_id": station, "nombre": station},
            "venta": {"seleccion": "1"}} for i, station in enumerate(["s1", "s2", "s3"])]
    (base / "data" / "ops.json").write_text(json.dumps({"operations": ops}))
    (base / "mapping.json").write_text(json.dumps({"machines": {}}))
    (base / "machines.json").write_text(json.dumps([
        {"machine_id": "m1", "station_id": "s1", "label": "MaquinaUno", "lessee": "adidas"},
        {"machine_id": "m2", "station_id": "s2", "label": "MaquinaDos", "lessee": "adidas"},
        {"machine_id": "m3", "station_id": "s3", "label": "MaquinaOtra", "lessee": "otro"},
    ]))
    config = {
        "enabled": True,
        "lessee": "adidas",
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
        self.access = ACCESS
        self.turned_off = TURNED_OFF

    def run_main(self, *extra):
        argv = ["send_monthly_sales_report.py", "--config", str(self.config), "--month", "2026-10", *extra]
        asked, self.logged = [], []

        def post(url, **kwargs):
            response = mock.Mock()
            if url == report.BALLBOX_RECIPIENTS_URL:
                ids = kwargs["json"]["externalMachineIds"]
                asked.append(ids)
                response.json.return_value = {"ok": True, "machines": [{"externalMachineId": i, "machineId": f"vm_{i}", "emails": self.access.get(i, []),
                                                                        "turnedOff": self.turned_off.get(i, [])} for i in ids]}
            elif url == report.BALLBOX_EMAIL_LOG_URL:
                self.logged.extend(kwargs["json"]["entries"])
                response.json.return_value = {"ok": True}
            else:
                response.json.return_value = {"id": "resend-test-id"}
            return response

        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(report, "send_telegram"), \
             mock.patch.object(report.requests, "post", side_effect=post) as posted, \
             mock.patch("builtins.print"):
            try:
                code = report.main()
            except SystemExit as exc:
                code = exc.code
        emails = {call.kwargs["json"]["to"][0]: call.kwargs["json"]["html"] for call in posted.call_args_list if call.args[0] == report.RESEND_API_URL}
        return code, emails, asked

    def test_dry_run_sends_nothing(self):
        code, emails, asked = self.run_main("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(emails, {})
        self.assertEqual(asked, [["m1", "m2"]])

    def test_each_person_gets_only_the_machines_they_can_see(self):
        code, emails, asked = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(asked, [["m1", "m2"]])  # only the lessee's machines
        self.assertEqual(sorted(emails), sorted(["ballbox@example.com", "ana@club.example", "noe@lessee.example"]))
        self.assertIn("MaquinaUno", emails["ana@club.example"])
        self.assertNotIn("MaquinaDos", emails["ana@club.example"])
        for to in ("noe@lessee.example", "ballbox@example.com"):
            self.assertIn("MaquinaUno", emails[to])
            self.assertIn("MaquinaDos", emails[to])
        self.assertNotIn("MaquinaOtra", "".join(emails.values()))
        self.assertTrue(report.SENT_LOG_PATH.exists())
        # Every email links to where it is turned off.
        self.assertIn('apagalo en <a href="https://ballbox.app/mis-maquinas/cuenta"', emails["ana@club.example"])

    def test_turned_off_people_get_nothing_and_every_send_is_logged_in_ballbox(self):
        code, emails, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertNotIn("quiet@lessee.example", emails)
        logged = {(e["recipient"], e["status"]): e for e in self.logged}
        self.assertEqual(sorted(logged), sorted([("ballbox@example.com", "sent"), ("ana@club.example", "sent"),
                                                 ("noe@lessee.example", "sent"), ("quiet@lessee.example", "off")]))
        self.assertEqual(logged[("ana@club.example", "sent")]["machineIds"], ["vm_m1"])
        self.assertEqual(logged[("noe@lessee.example", "sent")]["machineIds"], ["vm_m1", "vm_m2"])
        self.assertEqual(logged[("quiet@lessee.example", "off")]["machineIds"], ["vm_m2"])
        self.assertEqual(logged[("ana@club.example", "sent")]["resendId"], "resend-test-id")

    def test_nobody_with_access_sends_ballbox_copy_and_fails(self):
        self.access = {}
        code, emails, _ = self.run_main()
        self.assertNotEqual(code, 0)
        self.assertEqual(list(emails), ["ballbox@example.com"])
        self.assertFalse(report.SENT_LOG_PATH.exists())

    def test_not_twice_unless_forced(self):
        self.run_main()
        code, emails, _ = self.run_main()
        self.assertEqual((code, emails), (0, {}))
        code, emails, _ = self.run_main("--force")
        self.assertEqual(code, 0)
        self.assertEqual(len(emails), 3)


if __name__ == "__main__":
    unittest.main()
