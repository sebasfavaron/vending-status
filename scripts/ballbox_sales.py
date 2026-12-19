"""A month of sales from ballbox.app, for the monthly report.

Ballbox holds every sale of both payment paths: the Beetwallet operations the sales feed imports and its
own app's Mercado Pago QR purchases. `POST /api/internal/machine-sales` (ballbox
`lib/machine-monthly-sales.ts`) returns, per machine this repo knows by its `machine_id`, the sales of an
Argentina month counted the way the admin counts them: a finished Beetwallet operation, or an approved QR
purchase with a confirmed delivery and no refund. Each sale says where the machine stood when it was made.

`to_operations` turns that answer into the operations payload the report already renders, so the email
keeps its layout: `monto` in whole pesos, `fecha` in Argentina time (UTC-3), `estacion._id` the machine's
`station_id` from `config/machines_metadata.json`.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

# Argentina has no daylight saving time: a business day is [00:00, 24:00) at UTC-3, as in Ballbox.
AR_TZ = timezone(timedelta(hours=-3))
# Sales made while the machine stood at this club are the lessee's. A machine that moved on (TCN 2601070184
# left Lasaigues Almagro for Premium Padel Center on 2026-10-30) keeps only what it sold at the lessee's club.
DEFAULT_LESSEE_CLUBS = {"adidas": ["Lasaigues"]}
# Our own app's test products: Ballbox has no test flag on a product or a purchase (2026-12-19), so a purchase whose
# product name, as sold, has one of these words is a test and never reaches the client's report. Today that is
# "Prueba Ballbox" ($100, category Pruebas) and "Tubo de pelotas FAKE" ($1.000); no real product's name has one.
# A product's description is not read: "Bullpadel Next Tubo" says "Producto de prueba" and is a real sale.
# Beetwallet sales carry no product name; their tests stay in the config's `ignored_sales` (slot and amount).
TEST_PRODUCT = re.compile(r"\b(prueba|pruebas|fake|test)\b", re.IGNORECASE)


class BallboxSalesError(RuntimeError):
    """Ballbox could not give the month's sales: the report must not go out."""


def norm(value: Any) -> str:
    return str(value or "").strip()


def is_test_sale(sale: dict[str, Any]) -> bool:
    return norm(sale.get("source")) == "ballbox" and bool(TEST_PRODUCT.search(norm(sale.get("product"))))


def station_key(meta: dict[str, Any]) -> str:
    """The id the report joins sales on: the Beetwallet station when the metadata has one."""
    return norm(meta.get("station_id")) or f"ballbox:{norm(meta.get('machine_id'))}"


def with_station_keys(machines_meta: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**row, "station_id": station_key(row)} for row in machines_meta]


def fetch(url: str, secret: str, machine_ids: list[str], month: str, timeout: int = 30) -> dict[str, Any]:
    """The endpoint's answer. Raises BallboxSalesError on anything but a complete answer, so nothing is sent."""
    try:
        response = requests.post(url, headers={"Authorization": f"Bearer {secret}"},
                                 json={"externalMachineIds": machine_ids, "month": month}, timeout=timeout)
    except requests.RequestException as exc:
        raise BallboxSalesError(f"ballbox.app did not answer ({type(exc).__name__})") from exc
    if response.status_code == 404:
        raise BallboxSalesError("ballbox.app has no /api/internal/machine-sales yet (deploy the ballbox change first)")
    if response.status_code != 200:
        raise BallboxSalesError(f"ballbox.app answered {response.status_code} for the month's sales")
    body = response.json()
    if not body.get("ok") or body.get("month") != month or not isinstance(body.get("machines"), list):
        raise BallboxSalesError("ballbox.app answered without the month's sales")
    return body


def load(path: Path) -> dict[str, Any]:
    """A saved answer (render-only runs and tests)."""
    return json.loads(Path(path).read_text())


def club_matches(sale: dict[str, Any], clubs: list[str]) -> bool:
    if not clubs:
        return True
    wanted = {norm(c).lower() for c in clubs}
    return norm(sale.get("clubId")).lower() in wanted or norm(sale.get("clubName")).lower() in wanted


def to_operations(answer: dict[str, Any], machines_meta: list[dict[str, Any]], clubs: list[str]) -> dict[str, Any]:
    """Operations payload for the report, plus counts that never name a sale (this repo's logs are public)."""
    meta_by_id = {norm(row.get("machine_id")): row for row in machines_meta if norm(row.get("machine_id"))}
    operations, other_club, tests, unknown = [], 0, 0, []
    for machine in answer.get("machines") or []:
        machine_id = norm(machine.get("externalMachineId"))
        meta = meta_by_id.get(machine_id)
        if not meta:
            continue
        if not machine.get("known"):
            unknown.append(machine_id)
            continue
        for sale in machine.get("sales") or []:
            if is_test_sale(sale):
                tests += 1
                continue
            if not club_matches(sale, clubs):
                other_club += 1
                continue
            at = datetime.fromisoformat(norm(sale.get("occurredAt")).replace("Z", "+00:00")).astimezone(AR_TZ)
            operations.append({
                "_id": norm(sale.get("id")),
                "monto": int(sale.get("amountMinor") or 0) / 100,
                "fecha": at.isoformat(),
                "estacion": {"_id": station_key(meta), "nombre": norm(meta.get("label")) or machine_id},
                "venta": {"seleccion": norm(sale.get("slot"))},
                "source": norm(sale.get("source")),
                # Our own app's product as sold; a Beetwallet sale is named by its slot, as before.
                "producto": norm(sale.get("product")),
            })
    return {
        "meta": {"source": "ballbox.app", "month": answer.get("month"), "generated_at": datetime.now(timezone.utc).isoformat()},
        "operations": operations,
        "counts": {"sales": len(operations), "other_club": other_club, "test_sales": tests, "unknown_machines": len(unknown)},
        "unknown_machines": unknown,
    }
