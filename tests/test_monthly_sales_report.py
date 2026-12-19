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
        self.resend = [call.kwargs["json"] for call in posted.call_args_list if call.args[0] == report.RESEND_API_URL]
        self.stderr = "".join(str(call.args[0]) for call in printed.call_args_list if call.kwargs.get("file") is sys.stderr)
        emails = {payload["to"][0]: payload["html"] for payload in self.resend}
        stdout = [call for call in printed.call_args_list if call.kwargs.get("file") is not sys.stderr]
        self.summary = json.loads(stdout[-1].args[0]) if stdout else {}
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



class PreviewAndCorrected(Harness):
    """--preview-to: the full report to Sebas only, leaving the month's real send untouched. --corrected marks it."""

    def test_preview_goes_only_to_sebas(self):
        code, emails, asked = self.run_main("--preview-to", report.PREVIEW_RECIPIENT)
        self.assertEqual(code, 0)
        self.assertEqual([payload["to"] for payload in self.resend], [["sebastianfavaron@gmail.com"]])
        self.assertTrue(all("cc" not in payload and "bcc" not in payload for payload in self.resend))
        # Every machine of the lessee, as in Ballbox's copy; nobody with access is even looked up.
        self.assertIn("MaquinaUno", emails["sebastianfavaron@gmail.com"])
        self.assertIn("MaquinaDos", emails["sebastianfavaron@gmail.com"])
        self.assertEqual(asked, [])
        self.assertEqual((self.summary["status"], self.summary["preview_recipients"]), ("preview_sent", ["sebastianfavaron@gmail.com"]))
        # The recipient list is printed before the send.
        self.assertIn("preview recipients: sebastianfavaron@gmail.com", self.stderr)

    def test_preview_to_anyone_else_is_refused_before_any_email(self):
        for other in ("ana@club.example", "ballbox@example.com", "", "sebastianfavaron@gmail.com,ana@club.example",
                      "SebastianFavaron@gmail.com.evil.example"):
            code, emails, asked = self.run_main("--preview-to", other)
            self.assertEqual((code, emails, asked, self.sales_asked), (1, {}, [], []), other)
            self.assertEqual(self.summary["status"], "preview_recipient_refused")

    def test_preview_leaves_the_real_send_untouched(self):
        self.run_main("--preview-to", report.PREVIEW_RECIPIENT, "--corrected")
        # No sent log (the month's guard) and nothing in Ballbox's email log.
        self.assertFalse(report.SENT_LOG_PATH.exists())
        self.assertEqual(self.logged, [])
        # The real send still goes out afterwards.
        code, emails, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(len(emails), 3)

    def test_corrected_marks_subject_and_top_of_the_body(self):
        self.run_main("--preview-to", report.PREVIEW_RECIPIENT, "--corrected")
        payload = self.resend[0]
        self.assertEqual(payload["subject"], "Ballbox · Adidas: resumen ventas 2026-10 · Versión corregida")
        self.assertTrue(payload["text"].startswith("Versión corregida del reporte de octubre 2026."))
        self.assertIn("Versión corregida del reporte de octubre 2026.", payload["html"])
        self.assertLess(payload["html"].index("Versión corregida"), payload["html"].index("Monto total"))
        self.assertIs(self.summary["corrected"], True)

    def test_november_note_says_what_changed(self):
        self.assertEqual(report.correction_note("2026-11"),
                         "Versión corregida del reporte de noviembre 2026. Reemplaza al enviado el 1 de diciembre: "
                         "ahora incluye las ventas pagadas con QR desde la app de Ballbox.")

    def test_not_corrected_by_default(self):
        self.run_main("--preview-to", report.PREVIEW_RECIPIENT)
        self.assertNotIn("corregida", self.resend[0]["subject"])
        self.assertNotIn("corregida", self.resend[0]["html"])
        self.assertNotIn("corregida", self.resend[0]["text"])

    def test_corrected_client_send_marks_every_email(self):
        code, emails, _ = self.run_main("--corrected")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.resend), 3)
        for payload in self.resend:
            self.assertTrue(payload["subject"].endswith("· Versión corregida"))
            self.assertIn("Versión corregida del reporte de octubre 2026.", payload["html"])


class WorkflowPreviewMode(unittest.TestCase):
    """The workflow's preview mode uploads no marker and gives the script only Sebas's address."""

    def setUp(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        self.workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "monthly-sales-report.yml").read_text())
        self.steps = self.workflow["jobs"]["send"]["steps"]

    def test_markers_only_in_send_mode(self):
        uploads = [step for step in self.steps if str(step.get("uses", "")).startswith("actions/upload-artifact")]
        self.assertEqual(sorted(step["with"]["name"] for step in uploads),
                         ["monthly-report-attempt-${{ env.MONTH }}", "monthly-report-sent-${{ env.MONTH }}"])
        for step in uploads:
            self.assertEqual(step.get("if"), "env.MODE == 'send'")
        # The attempt marker's file is written only in send mode too.
        writer = [step for step in self.steps if "attempt.json" in str(step.get("run", ""))]
        self.assertTrue(writer)
        self.assertTrue(all(step.get("if") == "env.MODE == 'send'" for step in writer))

    def test_preview_passes_only_sebas_and_no_copy_list(self):
        send = next(step for step in self.steps if step.get("name") == "Render and send")
        self.assertIn('[[ "$MODE" == preview ]] && args+=(--preview-to sebastianfavaron@gmail.com)', send["run"])
        self.assertEqual(send["env"]["MONTHLY_REPORT_CC_EMAILS"],
                         "${{ needs.check.outputs.mode == 'send' && secrets.MONTHLY_REPORT_CC_EMAILS || '' }}")
        self.assertIn("preview", self.workflow[True]["workflow_dispatch"]["inputs"]["send_mode"]["options"])
        # The cron never previews nor marks a report as corrected.
        self.assertEqual(self.workflow[True]["workflow_dispatch"]["inputs"]["corrected"]["default"], False)


if __name__ == "__main__":
    unittest.main()
