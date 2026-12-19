"""Who send_monthly_sales_report.py emails, what each one sees, and when it refuses.

Recipients come from the Ballbox admin (whoever has access to each machine) and the month's sales from
ballbox.app (`/api/internal/machine-sales`). Fixtures are fake (no real addresses or sales). Ballbox and
Resend are mocked; nothing leaves the machine.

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


def sale(n: int, at: str = "2026-10-05T15:00:00Z", **extra) -> dict:
    return {"id": f"bw_op{n}", "source": "beetwallet", "occurredAt": at, "slot": "1", "product": None, "amountMinor": 100_000,
            "currency": "ARS", "clubId": "club_l", "clubName": "Lasaigues", "venueName": "Sede", **extra}


def answer(month: str = "2026-10", sales: dict | None = None, known: dict | None = None) -> dict:
    """What ballbox.app answers for the lessee's machines."""
    sales = {"m1": [sale(1)], "m2": [sale(2)], "m3": [sale(3)]} if sales is None else sales
    return {"ok": True, "month": month, "machines": [
        {"externalMachineId": i, "machineId": f"vm_{i}", "known": (known or {}).get(i, True), "sales": sales.get(i, []), "notCounted": {}}
        for i in ("m1", "m2", "m3")]}


def write_fixtures(base: Path) -> Path:
    (base / "mapping.json").write_text(json.dumps({"machines": {"m1": {"1": "Tubo OurVend"}}}))
    (base / "machines.json").write_text(json.dumps([
        {"machine_id": "m1", "station_id": "s1", "label": "MaquinaUno", "lessee": "adidas"},
        {"machine_id": "m2", "station_id": "s2", "label": "MaquinaDos", "lessee": "adidas"},
        {"machine_id": "m3", "station_id": "s3", "label": "MaquinaOtra", "lessee": "otro"},
    ]))
    config = {
        "enabled": True,
        "lessee": "adidas",
        "client_send_cc_emails": CC,
        "inventory_path": str(base / "missing-inventory.json"),
        "mapping_path": str(base / "mapping.json"),
        "machines_path": str(base / "machines.json"),
        "preview_path": str(base / "preview.html"),
    }
    path = base / "config.json"
    path.write_text(json.dumps(config))
    return path


class Harness(unittest.TestCase):
    """Runs main() with Ballbox and Resend mocked. No tests of its own."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(dir=TMP.name))
        self.config = write_fixtures(self.base)
        report.SENT_LOG_PATH.unlink(missing_ok=True)
        self.access = ACCESS
        self.turned_off = TURNED_OFF
        self.sales = answer()
        self.sales_status = 200

    def run_main(self, *extra):
        argv = ["send_monthly_sales_report.py", "--config", str(self.config), "--month", "2026-10", *extra]
        asked, self.logged, self.sales_asked = [], [], []

        def post(url, **kwargs):
            response = mock.Mock(status_code=200)
            if url == report.BALLBOX_SALES_URL:
                self.sales_asked.append(kwargs["json"])
                response.status_code = self.sales_status
                response.json.return_value = self.sales
            elif url == report.BALLBOX_RECIPIENTS_URL:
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
             mock.patch("builtins.print") as printed:
            try:
                code = report.main()
            except SystemExit as exc:
                code = exc.code
        emails = {call.kwargs["json"]["to"][0]: call.kwargs["json"]["html"] for call in posted.call_args_list if call.args[0] == report.RESEND_API_URL}
        self.summary = json.loads(printed.call_args_list[-1].args[0]) if printed.call_args_list else {}
        return code, emails, asked



class MonthlySalesReportRecipients(Harness):
    def test_dry_run_sends_nothing(self):
        code, emails, asked = self.run_main("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(emails, {})
        self.assertEqual(asked, [["m1", "m2"]])
        self.assertEqual(self.sales_asked, [{"externalMachineIds": ["m1", "m2"], "month": "2026-10"}])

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



class MonthlySalesFromBallbox(Harness):
    """The month's sales come from ballbox.app; without them nothing goes out."""

    def test_reads_ballbox_and_names_each_path_as_before(self):
        self.sales = answer(sales={"m1": [sale(1), sale(4, source="ballbox", slot="21", product="Tubo Speed RX", amountMinor=3_000_000)],
                                   "m2": [sale(2, clubId="club_p", clubName="Premium Padel Center")]})
        code, emails, _ = self.run_main()
        self.assertEqual(code, 0)
        html = emails["ballbox@example.com"]
        # Beetwallet sale: named by the config's slot mapping; own app: by Ballbox. The other club's sale is left out.
        self.assertIn("Tubo OurVend", html)
        self.assertIn("Tubo Speed RX", html)
        self.assertIn("Se registraron 2 ventas por $31.000", html)
        self.assertEqual((self.summary["sales_source"], self.summary["sales_other_club"]), ("ballbox.app", 1))

    def test_test_purchases_never_reach_the_report(self):
        own = {"source": "ballbox", "slot": "21"}
        self.sales = answer(sales={"m1": [sale(1), sale(4, product="Prueba Ballbox", amountMinor=10_000, **own),
                                          sale(5, product="Tubo de pelotas FAKE", amountMinor=100_000, **own),
                                          sale(6, product="Bullpadel Next Tubo", amountMinor=2_000_000, **own)]})
        code, emails, _ = self.run_main()
        self.assertEqual(code, 0)
        html = emails["ballbox@example.com"]
        self.assertNotIn("Prueba Ballbox", html)
        self.assertNotIn("FAKE", html)
        # A real product whose admin description says "Producto de prueba" still counts: only the name is read.
        self.assertIn("Bullpadel Next Tubo", html)
        self.assertIn("Se registraron 2 ventas por $21.000", html)
        self.assertEqual(self.summary["sales_tests_excluded"], 2)

    def test_test_words_match_whole_words_of_our_own_app_only(self):
        import ballbox_sales
        own = lambda name: {"source": "ballbox", "product": name}
        self.assertTrue(ballbox_sales.is_test_sale(own("Prueba Ballbox")))
        self.assertTrue(ballbox_sales.is_test_sale(own("Tubo de pelotas FAKE")))
        self.assertTrue(ballbox_sales.is_test_sale(own("Grip test")))
        for real in ("Tubo Speed RX", "Grip x1 Blanco Adidas", "Bullpadel Next Tubo", "Testarossa grip", "Comprueba"):
            self.assertFalse(ballbox_sales.is_test_sale(own(real)), real)
        # A Beetwallet sale has no product name; its tests are the config's ignored_sales.
        self.assertFalse(ballbox_sales.is_test_sale({"source": "beetwallet", "product": "Prueba"}))

    def test_argentina_month_and_day(self):
        # 2026-10-31 23:30 in Argentina is 2026-11-01 02:30 UTC: still October, on the 31st.
        self.sales = answer(sales={"m1": [sale(1, at="2026-11-01T02:30:00Z")]})
        with tempfile.TemporaryDirectory() as tmp:
            self.run_main("--dry-run", "--write-json", f"{tmp}/r.json")
            saved = json.loads(Path(f"{tmp}/r.json").read_text())
        self.assertEqual(saved["totals"]["ventas"], 1)
        self.assertEqual(saved["by_day"], [{"day": "2026-10-31", "ventas": 1, "monto_total": 1000.0}])

    def test_no_sales_endpoint_means_no_email(self):
        self.sales_status = 404
        code, emails, asked = self.run_main()
        self.assertEqual((code, emails, asked), (1, {}, []))
        self.assertEqual(self.summary["status"], "no_sales_data")
        self.assertIn("deploy the ballbox change first", self.summary["error"])
        self.assertFalse(report.SENT_LOG_PATH.exists())

    def test_sales_of_another_month_mean_no_email(self):
        self.sales = answer(month="2026-09")
        code, emails, _ = self.run_main()
        self.assertEqual((code, emails, self.summary["status"]), (1, {}, "no_sales_data"))

    def test_no_sale_at_the_lessee_club_means_no_email(self):
        other = {"clubId": "club_x", "clubName": "Renamed"}
        self.sales = answer(sales={"m1": [sale(1, **other)], "m2": [sale(2, **other)]})
        code, emails, _ = self.run_main()
        self.assertEqual((code, emails, self.summary["status"]), (1, {}, "no_sales_data"))

    def test_a_machine_ballbox_does_not_know_means_no_email(self):
        self.sales = answer(known={"m2": False})
        code, emails, _ = self.run_main()
        self.assertEqual((code, emails, self.summary["status"]), (1, {}, "unknown_machines"))

    def test_render_only_from_a_saved_answer(self):
        path = self.base / "sales.json"
        path.write_text(json.dumps(answer()))
        text = self.base / "body.txt"
        with mock.patch.dict(os.environ, {"BALLBOX_MACHINE_DATA_SHARED_SECRET": ""}):
            code, emails, asked = self.run_main("--dry-run", "--sales-json", str(path), "--text-path", str(text))
        self.assertEqual((code, emails, asked, self.sales_asked), (0, {}, [], []))
        self.assertIn("Ventas: 2", text.read_text())
        self.assertEqual(self.summary["status"], "preview_built")

    def test_saved_answer_never_sends(self):
        path = self.base / "sales.json"
        path.write_text(json.dumps(answer()))
        code, emails, _ = self.run_main("--sales-json", str(path))
        self.assertNotEqual(code, 0)
        self.assertEqual(emails, {})


if __name__ == "__main__":
    unittest.main()
