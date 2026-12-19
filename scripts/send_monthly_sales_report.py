#!/usr/bin/env python3
import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

import requests

import ballbox_sales
from lessee import get_lessee, get_lessee_label
from send_sales_report_email import build_segment_html, collect_sales_report

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / "config" / "monthly_sales_report.json"
DEFAULT_PREVIEW_PATH = Path("/home/sebas/runtime/ballbox/tmp/monthly_sales_report_preview.html")
DEFAULT_SECRET_ENV_PATHS = [
    Path("/home/sebas/runtime/secrets/resend.env"),
    Path("/home/sebas/runtime/secrets/ballbox-alerts.env"),
    ROOT / ".env",
]
RESEND_API_URL = "https://api.resend.com/emails"
# Who gets the report: whoever has access to the machines in the Ballbox admin (ballbox lib/machine-recipients.ts).
BALLBOX_BASE_URL = (os.environ.get("BALLBOX_BASE_URL") or "https://ballbox.app").rstrip("/")
BALLBOX_RECIPIENTS_URL = BALLBOX_BASE_URL + "/api/internal/machine-recipients"
# Every send (and every person who turned the report off) is logged in Ballbox's /admin/emails.
BALLBOX_EMAIL_LOG_URL = BALLBOX_BASE_URL + "/api/internal/email-log"
# The month's sales of both payment paths, counted as in the admin (ballbox lib/machine-monthly-sales.ts).
BALLBOX_SALES_URL = BALLBOX_BASE_URL + "/api/internal/machine-sales"
# Ballbox's Mi cuenta, where a recipient turns this report off. Every email says so at the bottom.
PREFERENCES_URL = BALLBOX_BASE_URL + "/mis-maquinas/cuenta"
TIMEOUT = 30
# The Pi keeps these logs on disk across months. GitHub Actions has no disk between runs, so
# the workflow points this at a temp dir it fills from (and saves to) run artifacts.
STATE_DIR = Path(os.environ.get("MONTHLY_REPORT_STATE_DIR") or "/home/sebas/runtime/ballbox/state")
SENT_LOG_PATH = STATE_DIR / "monthly_sales_report_sent.json"
TELEGRAM_NOTIFY = Path("/home/sebas/.agents/skills/telegram-notify/telegram-notify")
# The one address a preview (--preview-to) may go to: Sebas reviews a report before it reaches the client.
# Anything else is refused before any email, so a preview can never reach a client or Ballbox's copy list.
PREVIEW_RECIPIENT = "sebastianfavaron@gmail.com"
SPANISH_MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
                  "octubre", "noviembre", "diciembre"]
# --corrected: what changed, per month, in the line at the top of the email. Fixed text in the repo, never a
# workflow input, because it goes to the client as is. A month without an entry gets the generic line.
CORRECTION_NOTES = {
    "2026-11": "Reemplaza al enviado el 1 de diciembre: ahora incluye las ventas pagadas con QR desde la app de Ballbox.",
}

PALETTE_TEAL = "#004f64"
PALETTE_GOLD = "#ffb800"
PALETTE_LIME = "#b0d900"
PALETTE_MOSS = "#4f8a2d"
PALETTE_TEAL_SOFT = "#2c8799"
PALETTE_GOLD_SOFT = "#ffd054"
PALETTE_PANEL_DARK = "rgba(15,20,15,.80)"

ANOMALY_LABELS = {
    "suspicious_low_amount": "monto sospechosamente bajo",
    "price_mismatch": "precio cobrado distinto al esperado",
}

PRICE_STATUS_LABELS = {
    "matches_expected": "precio validado",
    "differs_from_expected": "precio distinto al esperado",
    "expected_price_pending": "precio pendiente de validar",
    "unclassified": "sin clasificar",
    "catalog_price": "precio del catálogo de Ballbox",
}


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


for env_path in DEFAULT_SECRET_ENV_PATHS:
    load_env_file(env_path)


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text())


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def normalize_text(value: Any) -> str:
    return str(value or "").strip()


def parse_amount(value: Any) -> float | None:
    try:
        return float(value)
    except Exception:
        return None


def money(value: float) -> str:
    return f"${value:,.0f}".replace(",", ".")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    if isinstance(value, set):
        return sorted(json_safe(item) for item in value)
    return value


def month_bounds(month: str) -> tuple[datetime, datetime]:
    """The Argentina month (UTC-3), as Ballbox counts it."""
    start = datetime.fromisoformat(f"{month}-01T00:00:00-03:00")
    year = start.year + (1 if start.month == 12 else 0)
    next_month = 1 if start.month == 12 else start.month + 1
    end = datetime.fromisoformat(f"{year:04d}-{next_month:02d}-01T00:00:00-03:00")
    return start, end


def parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except Exception:
        return None


def load_config(path: Path) -> dict[str, Any]:
    config = load_json(path, {}) or {}
    lessee = normalize_text(get_lessee(config) or "adidas")

    def resolve(value: Any, default: str | Path) -> Path:
        raw = normalize_text(value)
        if not raw:
            return Path(default)
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
        return ROOT / candidate

    return {
        "enabled": bool(config.get("enabled", False)),
        "lessee": lessee,
        # Only what the machines sold at these Ballbox clubs (id or name) is the lessee's; empty keeps everything.
        "ballbox_clubs": [normalize_text(c) for c in (config.get("ballbox_clubs") if config.get("ballbox_clubs") is not None
                                                      else ballbox_sales.DEFAULT_LESSEE_CLUBS.get(lessee, [])) if normalize_text(c)],
        "lessee_label": normalize_text(get_lessee_label(config) or "Adidas"),
        "sender_name": normalize_text(config.get("sender_name") or "Ballbox"),
        "sender_email": normalize_text(config.get("sender_email") or "communications@ballbox.app"),
        "reply_to": normalize_text(config.get("reply_to") or ""),
        # Ballbox's own copy, with every machine. Clients come from the Ballbox admin, not from here.
        # MONTHLY_REPORT_CC_EMAILS (comma-separated) adds to the config's list,
        # so the workflow can set it from a secret without rebuilding the config tarball.
        "cc_emails": list(dict.fromkeys(
            normalize_text(item)
            for item in [*(config.get("client_send_cc_emails") or []), *os.environ.get("MONTHLY_REPORT_CC_EMAILS", "").split(",")]
            if normalize_text(item)
        )),
        "subject_prefix": normalize_text(config.get("subject_prefix") or "Ballbox"),
        "logo_url": normalize_text(config.get("logo_url") or ""),
        "inventory_path": resolve(config.get("inventory_path"), ROOT / "site" / "ballbox" / "data" / "inventory.json"),
        "mapping_path": resolve(config.get("mapping_path"), "config/adidas_slot_products.json"),
        "machines_path": resolve(config.get("machines_path"), "config/machines_metadata.json"),
        "preview_path": resolve(config.get("preview_path"), DEFAULT_PREVIEW_PATH),
        "default_month": normalize_text(config.get("default_month") or datetime.now(timezone.utc).strftime("%Y-%m")),
    }


def build_machine_maps(machines_meta: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_machine_id = {}
    by_station_id = {}
    for row in machines_meta:
        machine_id = normalize_text(row.get("machine_id"))
        station_id = normalize_text(row.get("station_id"))
        if machine_id:
            by_machine_id[machine_id] = row
        if station_id:
            by_station_id[station_id] = row
    return by_machine_id, by_station_id


def build_ignored_index(mapping_config: dict[str, Any], by_machine_id: dict[str, dict[str, Any]]) -> dict[tuple[str, str, int], dict[str, Any]]:
    ignored = {}
    machine_notes = mapping_config.get("machine_notes") or {}
    for machine_id, note in machine_notes.items():
        machine = by_machine_id.get(machine_id) or {}
        station_id = normalize_text(machine.get("station_id"))
        for row in note.get("ignored_sales") or []:
            slot = normalize_text(row.get("slot"))
            amount = parse_amount(row.get("amount"))
            if not station_id or not slot or amount is None:
                continue
            ignored[(station_id, slot, int(round(amount * 100)))] = row
    return ignored


def resolve_operation_fields(op: dict[str, Any]) -> dict[str, Any]:
    venta = op.get("venta") or {}
    machine = venta.get("maquina") or {}
    estacion = op.get("estacion")
    if isinstance(estacion, dict):
        station_id = normalize_text(estacion.get("_id") or estacion.get("id") or estacion.get("uid"))
        station_name = normalize_text(estacion.get("nombre") or estacion.get("uid") or station_id)
    else:
        station_id = normalize_text(estacion or machine.get("_id") or machine.get("id"))
        station_name = normalize_text(machine.get("nombre") or station_id)
    slot = normalize_text(venta.get("seleccion"))
    amount = parse_amount(op.get("monto", op.get("amount")))
    timestamp = None
    for key in ("fecha", "createdAt", "updatedAt", "date"):
        timestamp = parse_dt(op.get(key))
        if timestamp:
            break
    if not timestamp:
        for key in ("fecha", "createdAt"):
            timestamp = parse_dt(venta.get(key))
            if timestamp:
                break
    return {
        "station_id": station_id,
        "station_name": station_name,
        "slot": slot,
        "amount": amount,
        "timestamp": timestamp,
        "op_id": normalize_text(op.get("_id") or op.get("id")),
    }


def classify_sales(config: dict[str, Any], month: str, operations_payload: dict[str, Any], machine_ids: set[str] | None = None) -> dict[str, Any]:
    mapping_config = load_json(config["mapping_path"], {}) or {}
    machines_meta = ballbox_sales.with_station_keys(only_machines(load_json(config["machines_path"], []) or [], machine_ids))
    operations = operations_payload.get("operations") or []
    by_machine_id, by_station_id = build_machine_maps(machines_meta)
    ignored_index = build_ignored_index(mapping_config, by_machine_id)
    price_expectations = mapping_config.get("price_expectations") or {}
    machine_notes = mapping_config.get("machine_notes") or {}
    start, end = month_bounds(month)

    included_sales = []
    excluded_sales = []
    anomalies = []
    price_evidence = defaultdict(lambda: {"machines": set(), "slots": set(), "count": 0, "amount_total": 0.0})

    for op in operations:
        row = resolve_operation_fields(op)
        if row["amount"] is None or row["timestamp"] is None:
            continue
        if row["timestamp"] < start or row["timestamp"] >= end:
            continue
        meta = by_station_id.get(row["station_id"]) or {}
        machine_id = normalize_text(meta.get("machine_id"))
        lessee = normalize_text(get_lessee(meta))
        if config["lessee"] and lessee != config["lessee"]:
            continue
        # Our own app's sales come named by Ballbox and use its slot numbers; the slot mapping and the ignored
        # test sales of the config are for the OurVend/Beetwallet slots.
        from_ballbox_app = op.get("source") == "ballbox"
        ignore_key = (row["station_id"], row["slot"], int(round(row["amount"] * 100)))
        if not from_ballbox_app and ignore_key in ignored_index:
            excluded_sales.append({
                **row,
                "machine_id": machine_id,
                "machine_label": normalize_text(meta.get("label") or row["station_name"]),
                "reason": normalize_text(ignored_index[ignore_key].get("reason") or "ignored"),
            })
            continue

        product = (normalize_text(op.get("producto")) if from_ballbox_app
                   else normalize_text((((mapping_config.get("machines") or {}).get(machine_id) or {}).get(row["slot"]))))
        price_info = price_expectations.get(product) or {}
        expected_price = price_info.get("expected_price")
        if isinstance(expected_price, (int, float)):
            if abs(row["amount"] - float(expected_price)) < 0.001:
                price_status = "matches_expected"
                evidence = price_evidence[product]
                evidence["machines"].add(normalize_text(meta.get("label") or row["station_name"]))
                evidence["slots"].add(row["slot"])
                evidence["count"] += 1
                evidence["amount_total"] += row["amount"]
            else:
                price_status = "differs_from_expected"
        elif product and from_ballbox_app:
            price_status = "catalog_price"
        elif product:
            price_status = "expected_price_pending"
        else:
            price_status = "unclassified"

        sale = {
            **row,
            "machine_id": machine_id,
            "machine_label": normalize_text(meta.get("label") or row["station_name"]),
            "site": normalize_text(meta.get("site")),
            "product": product or f"Slot {row['slot']}",
            "classification_status": "classified" if product else "unclassified",
            "price_status": price_status,
        }
        included_sales.append(sale)

        if row["amount"] <= 100:
            anomalies.append({**sale, "kind": "suspicious_low_amount", "kind_label": ANOMALY_LABELS["suspicious_low_amount"]})
        elif price_status == "differs_from_expected":
            anomalies.append({
                **sale,
                "kind": "price_mismatch",
                "kind_label": ANOMALY_LABELS["price_mismatch"],
                "expected_price": expected_price,
            })

    totals = {
        "ventas": len(included_sales),
        "monto_total": sum(row["amount"] for row in included_sales),
        "excluded_count": len(excluded_sales),
        "anomaly_count": len(anomalies),
        "classified_count": sum(1 for row in included_sales if row["classification_status"] == "classified"),
    }
    totals["classified_amount"] = sum(row["amount"] for row in included_sales if row["classification_status"] == "classified")

    by_machine = defaultdict(lambda: {"ventas": 0, "monto_total": 0.0})
    by_product = defaultdict(lambda: {"ventas": 0, "monto_total": 0.0, "machines": set(), "price_statuses": set()})
    by_day = defaultdict(lambda: {"ventas": 0, "monto_total": 0.0})
    by_slot = defaultdict(lambda: {"ventas": 0, "monto_total": 0.0, "machine_label": "", "product": "", "slot": ""})
    anomaly_by_machine = defaultdict(int)
    for row in included_sales:
        machine_key = row["machine_label"]
        by_machine[machine_key]["ventas"] += 1
        by_machine[machine_key]["monto_total"] += row["amount"]
        product_key = row["product"]
        by_product[product_key]["ventas"] += 1
        by_product[product_key]["monto_total"] += row["amount"]
        by_product[product_key]["machines"].add(row["machine_label"])
        by_product[product_key]["price_statuses"].add(row["price_status"])
        day_key = row["timestamp"].date().isoformat()
        by_day[day_key]["ventas"] += 1
        by_day[day_key]["monto_total"] += row["amount"]
        slot_key = (row["machine_label"], row["slot"], row["product"])
        slot_row = by_slot[slot_key]
        slot_row["ventas"] += 1
        slot_row["monto_total"] += row["amount"]
        slot_row["machine_label"] = row["machine_label"]
        slot_row["product"] = row["product"]
        slot_row["slot"] = row["slot"]

    by_machine_rows = [
        {"machine_label": label, **vals}
        for label, vals in sorted(by_machine.items(), key=lambda item: item[1]["monto_total"], reverse=True)
    ]
    by_product_rows = [
        {
            "product": product,
            "ventas": vals["ventas"],
            "monto_total": vals["monto_total"],
            "machines": sorted(vals["machines"]),
            "price_statuses": sorted(vals["price_statuses"]),
            "price_status_labels": [PRICE_STATUS_LABELS.get(status, status) for status in sorted(vals["price_statuses"])],
        }
        for product, vals in sorted(by_product.items(), key=lambda item: item[1]["monto_total"], reverse=True)
    ]
    by_day_rows = [
        {"day": day, **vals}
        for day, vals in sorted(by_day.items())
    ]
    by_slot_rows = [
        {
            **row,
            "slot_label": f"{row['machine_label']} · slot {row['slot']} · {row['product']}",
        }
        for row in sorted(by_slot.values(), key=lambda row: row["monto_total"], reverse=True)
    ]
    price_evidence_rows = [
        {
            "product": product,
            "count": vals["count"],
            "amount_total": vals["amount_total"],
            "machines": sorted(vals["machines"]),
            "slots": sorted(vals["slots"], key=lambda x: (len(x), x)),
        }
        for product, vals in sorted(price_evidence.items())
    ]
    anomaly_rows = sorted(anomalies, key=lambda row: row["timestamp"], reverse=True)
    excluded_rows = sorted(excluded_sales, key=lambda row: row["timestamp"], reverse=True)
    for row in anomaly_rows:
        anomaly_by_machine[row["machine_label"]] += 1
    anomaly_by_machine_rows = [
        {"machine_label": label, "anomalies": count}
        for label, count in sorted(anomaly_by_machine.items(), key=lambda item: item[1], reverse=True)
    ]

    return {
        "month": month,
        "generated_at": now_iso(),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "totals": totals,
        "by_machine": by_machine_rows,
        "by_product": by_product_rows,
        "by_day": by_day_rows,
        "top_slots": by_slot_rows[:10],
        "excluded_sales": excluded_rows,
        "anomalies": anomaly_rows,
        "anomaly_by_machine": anomaly_by_machine_rows,
        "price_evidence": price_evidence_rows,
        "machine_notes": machine_notes,
        "sales": sorted(included_sales, key=lambda row: row["timestamp"], reverse=True),
    }


def build_subject(prefix: str, lessee_label: str, month: str, corrected: bool = False) -> str:
    subject = f"{prefix} · {lessee_label}: resumen ventas {month}"
    return f"{subject} · Versión corregida" if corrected else subject


def correction_note(month: str) -> str:
    """The line at the top of a corrected report (--corrected), in the client's words."""
    year, number = month.split("-")
    note = CORRECTION_NOTES.get(month, "Reemplaza a la versión enviada antes.")
    return f"Versión corregida del reporte de {SPANISH_MONTHS[int(number) - 1]} {year}. {note}"


def build_horizontal_chart(rows: list[dict[str, Any]], *, label_key: str, value_key: str, value_formatter, bar_color: str, detail_formatter=None) -> str:
    if not rows:
        return "<p class='bbm-muted' style='margin:0;color:#667085'>Sin datos.</p>"
    max_value = max(float(row[value_key]) for row in rows) or 1.0
    blocks = []
    for row in rows:
        width = max(6.0, (float(row[value_key]) / max_value) * 100.0)
        detail = detail_formatter(row) if detail_formatter else value_formatter(float(row[value_key]))
        blocks.append(
            "<tr><td style='padding:8px 0'>"
            f"<div class='bbm-chart-label' style='font-size:13px;line-height:1.4;color:#111827;margin-bottom:6px'><strong>{escape(str(row[label_key]))}</strong> <span class='bbm-chart-value' style='color:#667085'>· {escape(detail)}</span></div>"
            f"<div class='bbm-track' style='height:10px;border-radius:999px;background:#edf1f7;overflow:hidden'><div style='width:{width:.2f}%;height:10px;border-radius:999px;background:{bar_color}'></div></div>"
            "</td></tr>"
        )
    return "<table role='presentation' width='100%' cellspacing='0' cellpadding='0'>" + "".join(blocks) + "</table>"


def build_vertical_day_chart(rows: list[dict[str, Any]], *, value_key: str, title_formatter, fill_style: str) -> str:
    if not rows:
        return "<p class='bbm-muted' style='margin:0;color:#667085'>Sin datos.</p>"
    max_value = max(float(row[value_key]) for row in rows) or 1.0
    cols = []
    for row in rows:
        height = max(10.0, (float(row[value_key]) / max_value) * 120.0)
        cols.append(
            "<td valign='bottom' style='padding:0 4px;text-align:center'>"
            f"<div style='height:120px;display:flex;align-items:flex-end;justify-content:center'><div title='{escape(title_formatter(row))}' style='width:100%;max-width:28px;height:{height:.2f}px;border-radius:10px 10px 4px 4px;background:{fill_style}'></div></div>"
            f"<div class='bbm-day-label' style='margin-top:8px;font-size:11px;color:#667085'>{escape(row['day'][5:])}</div>"
            "</td>"
        )
    return "<table role='presentation' width='100%' cellspacing='0' cellpadding='0'><tr>" + "".join(cols) + "</tr></table>"


def build_top_summary(report: dict[str, Any]) -> list[tuple[str, str]]:
    top_machine = report['by_machine'][0] if report['by_machine'] else None
    top_product = report['by_product'][0] if report['by_product'] else None
    summary = []
    if top_machine:
        summary.append(("Máquina líder", f"{top_machine['machine_label']} · {money(top_machine['monto_total'])}"))
    if top_product:
        summary.append(("Producto líder", f"{top_product['product']} · {money(top_product['monto_total'])}"))
    summary.append(("Máquinas", str(len(report['by_machine']))))
    summary.append(("Productos", str(len(report['by_product']))))
    return summary


def build_top_story_lines(report: dict[str, Any]) -> list[str]:
    totals = report['totals']
    top_machine = report['by_machine'][0] if report['by_machine'] else None
    top_product = report['by_product'][0] if report['by_product'] else None
    lines = [f"Se registraron {totals['ventas']} ventas por {money(totals['monto_total'])} en el período."]
    if top_machine and totals['monto_total']:
        share = (float(top_machine['monto_total']) / float(totals['monto_total'])) * 100.0
        lines.append(f"{top_machine['machine_label']} lideró el mes con {money(top_machine['monto_total'])} ({share:.0f}% del total).")
    if top_product and totals['monto_total']:
        share = (float(top_product['monto_total']) / float(totals['monto_total'])) * 100.0
        lines.append(f"{top_product['product']} fue el producto más fuerte con {money(top_product['monto_total'])} ({share:.0f}% del total).")
    return lines


def build_text_body(report: dict[str, Any], lessee_label: str, note: str = "") -> str:
    totals = report["totals"]
    lines = [
        *([note, ""] if note else []),
        f"Resumen mensual de ventas — {lessee_label}",
        "",
        f"Período: {report['month']}",
        f"Ventas: {totals['ventas']}",
        f"Monto total: {money(totals['monto_total'])}",
        "",
        "Por máquina:",
    ]
    for row in report["by_machine"]:
        lines.append(f"- {row['machine_label']}: {row['ventas']} ventas · {money(row['monto_total'])}")
    lines.extend(["", "Por producto:"])
    for row in report["by_product"]:
        status = ", ".join(row["price_status_labels"])
        lines.append(f"- {row['product']}: {row['ventas']} ventas · {money(row['monto_total'])} · {status}")
    lines.extend(["", f"Para dejar de recibirlo, apagalo en Mi cuenta: {PREFERENCES_URL}"])
    return "\n".join(lines)


def build_machine_mix_section(machine_report: dict[str, Any], *, interactive: bool = True) -> str:
    legend_items = []
    for product, color in sorted(machine_report["product_colors"].items(), key=lambda item: item[0].lower()):
        legend_items.append(
            # inline-block + vertical-align, not inline-flex/gap: Gmail drops flex, which left the dot
            # high and touching the text.
            "<span class='bbm-legend-item' style='display:inline-block;white-space:nowrap;margin:0 12px 8px 0;font-size:12px;line-height:16px;color:#27414f'>"
            f"<span class='bbm-swatch' style='display:inline-block;width:10px;height:10px;border-radius:999px;background:{color};box-shadow:0 0 0 1px rgba(0,79,100,.10);vertical-align:middle;margin:0 6px 2px 0'></span>"
            f"<span style='vertical-align:middle'>{escape(product)}</span>"
            "</span>"
        )

    machine_cards = []
    for machine in machine_report["machine_sections"]:
        rows = []
        for day_row in machine.get("collapsed_day_rows") or machine["day_rows"]:
            if day_row.get("kind") == "gap":
                start_label = day_row["start_day"][8:10]
                end_label = day_row["end_day"][8:10]
                day_label = start_label if start_label == end_label else f"{start_label}–{end_label}"
                sales_label = "sin ventas" if day_row["gap_count"] <= 1 else f"sin ventas · {day_row['gap_count']} días"
                rows.append(
                    "<tr>"
                    f"<td style='padding:7px 8px;color:#486170;font-size:12px;white-space:nowrap'>{escape(day_label)}</td>"
                    "<td style='padding:7px 8px'><div class='bbm-gap-bar' style='height:16px;border-radius:999px;background:linear-gradient(90deg,#edf4f7 0%,#f9fbfc 100%);border:1px dashed rgba(0,79,100,.16)'></div></td>"
                    f"<td style='padding:7px 8px;color:#7c8f9b;font-size:12px;text-align:right;white-space:nowrap' colspan='2'>{escape(sales_label)}</td>"
                    "</tr>"
                )
                continue
            rows.append(
                "<tr>"
                f"<td style='padding:6px 8px;color:#0f2231;font-size:12px;white-space:nowrap'>{escape(day_row['day'][8:10])}</td>"
                f"<td style='padding:6px 8px'>{build_segment_html(day_row['segments'], interactive=interactive)}</td>"
                f"<td style='padding:6px 8px;color:#486170;font-size:12px;text-align:right;white-space:nowrap'>{money(day_row['total_amount']) if day_row['total_amount'] else '—'}</td>"
                f"<td style='padding:6px 8px;color:#486170;font-size:12px;text-align:right;white-space:nowrap'>{day_row['total_sales'] if day_row['total_sales'] else '—'}</td>"
                "</tr>"
            )

        top_products = "".join(
            [
                "<tr>"
                f"<td style='padding:4px 0;color:#0f2231;font-size:12px'><span class='bbm-swatch' style='display:inline-block;width:10px;height:10px;border-radius:999px;background:{row['color']};box-shadow:0 0 0 1px rgba(0,79,100,.10);margin:0 8px 0 0;vertical-align:middle'></span>{escape(row['product'])}</td>"
                f"<td style='padding:4px 0;color:#486170;font-size:12px;text-align:right'>{money(row['amount'])}</td>"
                f"<td style='padding:4px 0;color:#486170;font-size:12px;text-align:right'>{row['sales']}</td>"
                "</tr>"
                for row in machine['product_totals'][:6]
            ]
        ) or "<tr><td colspan='3' style='padding:4px 0;color:#7c8f9b;font-size:12px'>Sin ventas en el período.</td></tr>"

        machine_cards.append(
            "<div class='bbm-panel bbm-machine-card' style='border:1px solid rgba(0,79,100,.10);border-radius:20px;padding:18px 18px 14px;background:#ffffff;margin:0 0 16px 0;box-shadow:0 22px 60px -52px rgba(0,79,100,.22)'>"
            f"<div class='bbm-strong' style='font-size:18px;line-height:1.3;font-weight:700;color:#0f2231'>{escape(machine['label'])}</div>"
            f"<div class='bbm-muted' style='font-size:13px;line-height:1.5;color:#486170;margin:4px 0 12px 0'>{escape(machine['site'])}</div>"
            "<table role='presentation' cellpadding='0' cellspacing='0' width='100%' style='border-collapse:collapse;margin:0 0 12px 0'><tr>"
            f"<td style='padding:0 16px 0 0'><div class='bbm-muted' style='font-size:12px;color:#486170'>Ventas</div><div class='bbm-strong' style='font-size:24px;font-weight:700;color:#0f2231'>{machine['total_sales']}</div></td>"
            f"<td><div class='bbm-muted' style='font-size:12px;color:#486170'>Monto</div><div class='bbm-strong' style='font-size:24px;font-weight:700;color:#0f2231'>{money(machine['total_amount'])}</div></td>"
            "</tr></table>"
            "<table class='bbm-panel bbm-table' role='presentation' cellpadding='0' cellspacing='0' width='100%' style='border-collapse:collapse;border-spacing:0;background:#f7fafb;border:1px solid rgba(0,79,100,.08);border-radius:14px;table-layout:fixed'>"
            "<tr><th align='left' style='padding:8px;color:#486170;font-size:11px;width:12%'>Día</th><th align='left' style='padding:8px;color:#486170;font-size:11px;width:52%'>Mix por producto (% monto)</th><th align='right' style='padding:8px;color:#486170;font-size:11px;width:22%'>Monto</th><th align='right' style='padding:8px;color:#486170;font-size:11px;width:14%'>Ventas</th></tr>"
            + "".join(rows)
            + "</table>"
            "<div class='bbm-strong' style='margin:14px 0 8px 0;font-size:12px;font-weight:700;color:#0f2231'>Top productos del mes</div>"
            "<table role='presentation' cellpadding='0' cellspacing='0' width='100%' style='border-collapse:collapse'>"
            + top_products
            + "</table>"
            "</div>"
        )

    return (
        "<h3 class='bbm-heading' style='margin:28px 0 10px 0;font-size:18px;color:#111827'>Por máquina</h3>"
        "<div class='bbm-muted' style='margin:0 0 10px 0;color:#486170;font-size:14px;line-height:1.6'>"
        "Cada fila representa un día del mes. La banda se divide por producto según el porcentaje del monto vendido en esa máquina ese día."
        "</div>"
        f"<div style='margin:0 0 10px 0'>{''.join(legend_items) or "<span class='bbm-muted' style='font-size:12px;color:#7c8f9b'>Sin productos con ventas.</span>"}</div>"
        + "".join(machine_cards)
    )


def build_html_body(report: dict[str, Any], machine_report: dict[str, Any], lessee_label: str, logo_url: str | None, *, interactive: bool = True, dark_mode_css: bool = True, note: str = "") -> str:
    totals = report["totals"]
    top_story_lines = build_top_story_lines(report)
    preheader = " · ".join([note, *top_story_lines[:3]] if note else top_story_lines[:3])
    note_html = (f"<div class='bbm-panel' style='margin-top:20px;background:#fff8e1;border:1px solid {PALETTE_GOLD};border-radius:14px;"
                 f"padding:12px 16px;color:#5c4400;font-size:14px;line-height:1.5'><strong>{escape(note)}</strong></div>") if note else ""
    metric_cards = [
        ("Ventas", str(totals["ventas"])),
        ("Monto total", money(totals["monto_total"])),
    ]
    card_width = 100 / max(len(metric_cards), 1)
    cards_html = "".join(
        f"<td style='width:{card_width:.0f}%;padding:0 6px 12px 6px'><div class='bbm-panel' style='border:1px solid #e9ecf1;border-radius:18px;background:#ffffff;padding:16px'><div class='bbm-muted' style='font-size:12px;color:#667085;text-transform:uppercase;letter-spacing:.08em'>{escape(label)}</div><div class='bbm-strong' style='margin-top:8px;font-size:24px;font-weight:700;color:#111827'>{escape(value)}</div></div></td>"
        for label, value in metric_cards
    )
    top_summary = build_top_summary(report)
    summary_html = "".join(
        f"<td style='padding:0 6px 12px 6px'><div class='bbm-panel' style='border:1px solid #dbe2ea;border-radius:16px;background:#ffffff;padding:14px 16px'><div class='bbm-muted' style='font-size:12px;color:#667085;text-transform:uppercase;letter-spacing:.08em'>{escape(label)}</div><div class='bbm-strong' style='margin-top:6px;font-size:15px;font-weight:700;color:#111827;line-height:1.4'>{escape(value)}</div></div></td>"
        for label, value in top_summary
    )
    top_story_html = "".join(
        f"<li style='margin:0 0 8px 0'>{escape(line)}</li>"
        for line in top_story_lines
    )
    revenue_product_chart = build_horizontal_chart(
        report["by_product"],
        label_key="product",
        value_key="monto_total",
        value_formatter=money,
        detail_formatter=lambda row: f"{money(row['monto_total'])} · {row['ventas']} ventas",
        bar_color=f"linear-gradient(90deg,{PALETTE_GOLD_SOFT} 0%,{PALETTE_GOLD} 100%)",
    )
    machine_mix_section = build_machine_mix_section(machine_report, interactive=interactive)
    logo_html = f"<img src='{escape(logo_url)}' alt='Ballbox' width='170' style='display:block;width:170px;max-width:100%;height:auto;border:0;margin:0 0 18px 0' />" if logo_url else ""
    tooltip_css = ""
    meta_color_scheme = ""
    dark_css = ""
    if dark_mode_css:
        meta_color_scheme = "<meta name='color-scheme' content='light dark'>\n    <meta name='supported-color-schemes' content='light dark'>"
        dark_css = """
      @media (prefers-color-scheme: dark) {
        .bbm-body, .bbm-body-table, .bbm-content { background:#07111f !important; color:#ffffff !important; }
        .bbm-panel, .bbm-machine-card, .bbm-table, .bbm-data-table { background:rgba(15,20,15,.80) !important; border-color:rgba(255,255,255,.10) !important; box-shadow:0 24px 70px -48px rgba(0,0,0,.65) !important; }
        .bbm-heading, .bbm-strong, .bbm-panel .bbm-strong, .bbm-machine-card .bbm-strong { color:#ffffff !important; }
        .bbm-muted, .bbm-chart-label, .bbm-chart-value, .bbm-day-label, .bbm-list, .bbm-panel td, .bbm-panel th, .bbm-machine-card td, .bbm-machine-card th { color:rgba(255,255,255,.72) !important; }
        .bbm-data-table td, .bbm-data-table th, .bbm-table td, .bbm-table th { color:rgba(255,255,255,.72) !important; border-bottom-color:rgba(255,255,255,.08) !important; }
        .bbm-data-table th, .bbm-table th { color:rgba(255,255,255,.56) !important; }
        .bbm-legend-item { color:rgba(255,255,255,.82) !important; }
        .bbm-swatch { box-shadow:0 0 0 1px rgba(255,255,255,.08) !important; }
        .bbm-track { background:rgba(255,255,255,.08) !important; }
        .bbm-gap-bar { background:linear-gradient(90deg,#101410 0%,#0b0f0b 100%) !important; border-color:rgba(255,255,255,.10) !important; }
        .bb-bar { background:#0b0f0b !important; box-shadow:inset 0 0 0 1px rgba(255,255,255,.08) !important; }
      }
      [data-ogsc] .bbm-body, [data-ogsb] .bbm-body, [data-ogsc] .bbm-body-table, [data-ogsb] .bbm-body-table, [data-ogsc] .bbm-content, [data-ogsb] .bbm-content { background:#07111f !important; color:#ffffff !important; }
      [data-ogsc] .bbm-panel, [data-ogsb] .bbm-panel, [data-ogsc] .bbm-machine-card, [data-ogsb] .bbm-machine-card, [data-ogsc] .bbm-table, [data-ogsb] .bbm-table, [data-ogsc] .bbm-data-table, [data-ogsb] .bbm-data-table { background:rgba(15,20,15,.80) !important; border-color:rgba(255,255,255,.10) !important; box-shadow:0 24px 70px -48px rgba(0,0,0,.65) !important; }
      [data-ogsc] .bbm-heading, [data-ogsb] .bbm-heading, [data-ogsc] .bbm-strong, [data-ogsb] .bbm-strong, [data-ogsc] .bbm-panel .bbm-strong, [data-ogsb] .bbm-panel .bbm-strong, [data-ogsc] .bbm-machine-card .bbm-strong, [data-ogsb] .bbm-machine-card .bbm-strong { color:#ffffff !important; }
      [data-ogsc] .bbm-muted, [data-ogsb] .bbm-muted, [data-ogsc] .bbm-chart-label, [data-ogsb] .bbm-chart-label, [data-ogsc] .bbm-chart-value, [data-ogsb] .bbm-chart-value, [data-ogsc] .bbm-day-label, [data-ogsb] .bbm-day-label, [data-ogsc] .bbm-list, [data-ogsb] .bbm-list, [data-ogsc] .bbm-panel td, [data-ogsb] .bbm-panel td, [data-ogsc] .bbm-panel th, [data-ogsb] .bbm-panel th, [data-ogsc] .bbm-machine-card td, [data-ogsb] .bbm-machine-card td, [data-ogsc] .bbm-machine-card th, [data-ogsb] .bbm-machine-card th { color:rgba(255,255,255,.72) !important; }
      [data-ogsc] .bbm-data-table td, [data-ogsb] .bbm-data-table td, [data-ogsc] .bbm-data-table th, [data-ogsb] .bbm-data-table th, [data-ogsc] .bbm-table td, [data-ogsb] .bbm-table td, [data-ogsc] .bbm-table th, [data-ogsb] .bbm-table th { color:rgba(255,255,255,.72) !important; border-bottom-color:rgba(255,255,255,.08) !important; }
      [data-ogsc] .bbm-data-table th, [data-ogsb] .bbm-data-table th, [data-ogsc] .bbm-table th, [data-ogsb] .bbm-table th { color:rgba(255,255,255,.56) !important; }
      [data-ogsc] .bbm-legend-item, [data-ogsb] .bbm-legend-item { color:rgba(255,255,255,.82) !important; }
      [data-ogsc] .bbm-swatch, [data-ogsb] .bbm-swatch { box-shadow:0 0 0 1px rgba(255,255,255,.08) !important; }
      [data-ogsc] .bbm-track, [data-ogsb] .bbm-track { background:rgba(255,255,255,.08) !important; }
      [data-ogsc] .bbm-gap-bar, [data-ogsb] .bbm-gap-bar { background:linear-gradient(90deg,#101410 0%,#0b0f0b 100%) !important; border-color:rgba(255,255,255,.10) !important; }
      [data-ogsc] .bb-bar, [data-ogsb] .bb-bar { background:#0b0f0b !important; box-shadow:inset 0 0 0 1px rgba(255,255,255,.08) !important; }
"""
    root_rule = ":root { color-scheme: light dark; supported-color-schemes: light dark; }" if dark_mode_css else ""
    return f"""
<html>
  <head>
    {meta_color_scheme}
    <style>
      {root_rule}
      .bb-bar {{ position:relative; height:16px; border-radius:999px; background:#dfe9ee; box-shadow:inset 0 0 0 1px rgba(0,79,100,.10); overflow:visible; z-index:1; }}
      .bb-bar-inner {{ height:16px; border-radius:999px; overflow:visible; position:relative; z-index:2; }}
      .bb-seg {{ outline:none; position:relative; z-index:3; }}
      .bb-seg + .bb-seg {{ box-shadow:inset 1px 0 0 rgba(255,255,255,.24); }}
{tooltip_css}{dark_css}    </style>
  </head>
  <body class="bbm-body" style="margin:0;padding:0;background:#f5f7fb;color:#111827;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
    <div style="display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;">{escape(preheader)}</div>
    <table class="bbm-body-table" role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f5f7fb;padding:28px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:720px;background:#0f140f;border-radius:28px;overflow:hidden;">
            <tr>
              <td style="padding:32px 28px 18px 28px;background:radial-gradient(circle at top left, rgba(196,214,0,0.24), rgba(15,20,15,0) 40%), linear-gradient(180deg, #111711 0%, #0f140f 100%);">
                {logo_html}
                <div style="display:inline-block;padding:7px 12px;border-radius:999px;background:rgba(196,214,0,0.16);border:1px solid rgba(196,214,0,0.25);color:#d7f53b;font-size:12px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;">Resumen mensual</div>
                <h1 style="margin:18px 0 10px 0;font-size:32px;line-height:1.1;color:#ffffff;">Resumen de ventas {escape(lessee_label)}</h1>
                <p style="margin:0;font-size:16px;line-height:1.6;color:rgba(255,255,255,0.78);">Período {escape(report['month'])}</p>
              </td>
            </tr>
            <tr>
              <td class="bbm-content" style="padding:0 28px 30px 28px;background:#f5f7fb;">
                {note_html}
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:20px;"><tr>{cards_html}</tr></table>
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:6px;"><tr>{summary_html}</tr></table>
                <div class="bbm-panel" style="margin-top:8px;background:#ffffff;border:1px solid #e9ecf1;border-radius:18px;padding:18px 20px;">
                  <h3 class="bbm-heading" style="margin:0 0 10px 0;font-size:18px;color:#111827">Info clave</h3>
                  <ul class="bbm-list" style="margin:0;padding-left:20px;color:#344054;font-size:14px;line-height:1.6;">{top_story_html}</ul>
                </div>
                {machine_mix_section}
                <h3 class="bbm-heading" style="margin:28px 0 10px 0;font-size:18px;color:#111827">Monto por producto</h3>
                <div class="bbm-panel" style="background:#ffffff;border:1px solid #e9ecf1;border-radius:18px;padding:18px;">{revenue_product_chart}</div>
                <p class="bbm-muted" style="margin:28px 0 0 0;font-size:12px;line-height:1.7;color:#667085;">Reporte generado desde las ventas registradas del período.<br />Para dejar de recibirlo, apagalo en <a href="{escape(PREFERENCES_URL)}" style="color:#2c8799;text-decoration:underline;">Mi cuenta</a>.</p>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>
""".strip()


def send_resend_email(api_key: str, *, sender_name: str, sender_email: str, reply_to: str, recipients: list[str], subject: str, text_body: str, html_body: str, cc: list[str] | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
    payload = {
        "from": f"{sender_name} <{sender_email}>",
        "to": recipients,
        "subject": subject,
        "text": text_body,
        "html": html_body,
    }
    if reply_to:
        payload["reply_to"] = reply_to
    if cc:
        payload["cc"] = cc
    response = requests.post(
        RESEND_API_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            **({"Idempotency-Key": idempotency_key[:256]} if idempotency_key else {}),
        },
        json=payload,
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def send_telegram(message: str) -> None:
    if not TELEGRAM_NOTIFY.exists():
        return
    try:
        subprocess.run([str(TELEGRAM_NOTIFY), message], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except Exception:
        pass


def load_month_log(path: Path) -> dict[str, Any]:
    return load_json(path, {}) or {}


def record_month_log(path: Path, month: str, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    log = load_month_log(path)
    log[month] = entry
    path.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n")


def only_machines(machines_meta: list[dict[str, Any]], machine_ids: set[str] | None) -> list[dict[str, Any]]:
    """The report filters by machines_meta: a machine left out of it is left out of every figure."""
    if machine_ids is None:
        return machines_meta
    return [row for row in machines_meta if normalize_text(row.get("machine_id")) in machine_ids]


def lessee_machine_ids(config: dict[str, Any]) -> list[str]:
    machines_meta = load_json(config["machines_path"], []) or []
    return [normalize_text(row.get("machine_id")) for row in machines_meta
            if normalize_text(row.get("machine_id")) and normalize_text(get_lessee(row)) == config["lessee"]]


def ballbox_secret() -> str:
    secret = normalize_text(os.getenv("BALLBOX_MACHINE_DATA_SHARED_SECRET"))
    if not secret:
        raise SystemExit("missing BALLBOX_MACHINE_DATA_SHARED_SECRET (needed to read the machines' sales and who has access to them)")
    return secret


def fetch_machine_access(machine_ids: list[str]) -> dict[str, dict[str, Any]]:
    """machine_id -> {emails, turned_off, ballbox_id}. `emails` get the report; `turned_off` have access but
    turned the monthly report off in Ballbox's Mi cuenta. Never logged: this repo is public."""
    response = requests.post(BALLBOX_RECIPIENTS_URL, headers={"Authorization": f"Bearer {ballbox_secret()}"},
                             json={"externalMachineIds": machine_ids}, timeout=TIMEOUT)
    response.raise_for_status()
    clean = lambda values: [normalize_text(e).lower() for e in values or [] if normalize_text(e)]
    return {row["externalMachineId"]: {"emails": clean(row.get("emails")), "turned_off": clean(row.get("turnedOff")),
                                       "ballbox_id": row.get("machineId") or row["externalMachineId"]}
            for row in response.json().get("machines") or []}


def report_to_ballbox_log(entries: list[dict[str, Any]]) -> None:
    """Best effort: a log failure never retries or undoes an email that went out."""
    if not entries:
        return
    try:
        for start in range(0, len(entries), 200):
            response = requests.post(BALLBOX_EMAIL_LOG_URL, headers={"Authorization": f"Bearer {ballbox_secret()}"},
                                     json={"kind": "monthly_report", "entries": entries[start:start + 200]}, timeout=TIMEOUT)
            response.raise_for_status()
    except Exception as exc:
        print(f"could not log the sends in Ballbox: {type(exc).__name__}", file=sys.stderr)


def machines_by_email(access: dict[str, dict[str, Any]], field: str = "emails") -> dict[str, set[str]]:
    machines_of = defaultdict(set)
    for machine_id, row in access.items():
        for email in row.get(field) or []:
            machines_of[email].add(machine_id)
    return machines_of


def recipient_groups(access: dict[str, dict[str, Any]]) -> list[tuple[tuple[str, ...], list[str]]]:
    """Each person gets the report of exactly the machines they can see: people with the same machines share a render."""
    machines_of = machines_by_email(access)
    groups = defaultdict(list)
    for email, machine_ids in machines_of.items():
        groups[tuple(sorted(machine_ids))].append(email)
    return sorted((machines, sorted(emails)) for machines, emails in groups.items())


def month_sales(config: dict[str, Any], month: str, machine_ids: list[str], sales_json: str | None) -> dict[str, Any]:
    """The month's sales from ballbox.app (or a saved answer of it), as an operations payload."""
    answer = (ballbox_sales.load(Path(sales_json)) if sales_json
              else ballbox_sales.fetch(BALLBOX_SALES_URL, ballbox_secret(), machine_ids, month, TIMEOUT) if machine_ids
              else {"ok": True, "month": month, "machines": []})
    if answer.get("month") != month:
        raise ballbox_sales.BallboxSalesError(f"the sales are for {answer.get('month')}, not {month}")
    sales = ballbox_sales.to_operations(answer, load_json(config["machines_path"], []) or [], config["ballbox_clubs"])
    if sales["counts"]["other_club"] and not sales["counts"]["sales"]:
        # Most likely the club was renamed in Ballbox: a report of zero sales would be wrong, not empty.
        raise ballbox_sales.BallboxSalesError(f"every sale was made away from {config['ballbox_clubs']}; check ballbox_clubs")
    return sales


def render_report(config: dict[str, Any], month: str, operations_payload: dict[str, Any], machine_ids: set[str] | None = None, note: str = "") -> dict[str, Any]:
    report = classify_sales(config, month, operations_payload, machine_ids)
    machine_report = collect_sales_report(
        operations_payload=operations_payload,
        inventory_payload=load_json(config["inventory_path"], {}) or {},
        mapping_payload=load_json(config["mapping_path"], {}) or {},
        machines_meta=ballbox_sales.with_station_keys(only_machines(load_json(config["machines_path"], []) or [], machine_ids)),
        target_lessee=config["lessee"],
        month_key=month,
    )
    return {
        "report": report,
        "machine_count": len(machine_report["machine_sections"]),
        "text": build_text_body(report, config["lessee_label"], note),
        "preview_html": build_html_body(report, machine_report, config["lessee_label"], config["logo_url"], interactive=False, dark_mode_css=True, note=note),
        "html": build_html_body(report, machine_report, config["lessee_label"], config["logo_url"], interactive=False, dark_mode_css=False, note=note),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Send the monthly sales report to whoever has access to the lessee's machines in Ballbox, plus Ballbox's copy. No review step since 2026-12-01.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    parser.add_argument("--month", help="YYYY-MM")
    parser.add_argument("--dry-run", action="store_true", help="Build the preview and count recipients, no email, no state changes")
    parser.add_argument("--write-json", help="Write report JSON to path")
    parser.add_argument("--preview-path", help="Write HTML preview to this path")
    parser.add_argument("--text-path", help="Also write the plain-text body to this path")
    parser.add_argument("--sales-json", help="Render from a saved /api/internal/machine-sales answer instead of asking ballbox.app (only with --dry-run)")
    parser.add_argument("--force", action="store_true", help="Bypass the already-sent guard")
    parser.add_argument("--preview-to", help=f"Email the full report only to this address, which must be {PREVIEW_RECIPIENT}: "
                                             "nobody with access, no Ballbox copy, no Ballbox email log, no sent log")
    parser.add_argument("--corrected", action="store_true", help="Mark the report as a corrected version (subject and a line at the top)")
    args = parser.parse_args()
    preview_to = normalize_text(args.preview_to)
    if args.preview_to is not None and preview_to != PREVIEW_RECIPIENT:
        print(json.dumps({"status": "preview_recipient_refused", "error": f"--preview-to only goes to {PREVIEW_RECIPIENT}"}, ensure_ascii=False, indent=2))
        return 1
    if preview_to and args.dry_run:
        raise SystemExit("--preview-to sends one email: leave out --dry-run")

    config = load_config(Path(args.config))
    if args.preview_path:
        config["preview_path"] = Path(args.preview_path)
    month = normalize_text(args.month) or config["default_month"]
    if args.sales_json and not args.dry_run:
        raise SystemExit("--sales-json only renders: pass --dry-run")
    machine_ids = lessee_machine_ids(config)
    try:
        sales = month_sales(config, month, machine_ids, args.sales_json)
    except ballbox_sales.BallboxSalesError as exc:
        # Nothing goes out without the month's sales.
        print(json.dumps({"status": "no_sales_data", "month": month, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    note = correction_note(month) if args.corrected else ""
    full = render_report(config, month, sales, note=note)
    report = full["report"]

    if args.write_json:
        out = Path(args.write_json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(json_safe(report), ensure_ascii=False, indent=2) + "\n")

    subject = build_subject(config["subject_prefix"], config["lessee_label"], month, args.corrected)
    write_text(config["preview_path"], full["preview_html"])
    if args.text_path:
        write_text(Path(args.text_path), full["text"])

    # A dry run without the Ballbox secret still checks the render; it just cannot count recipients.
    # A preview goes to one fixed address and never asks who has access.
    can_ask = not preview_to and (bool(normalize_text(os.getenv("BALLBOX_MACHINE_DATA_SHARED_SECRET"))) or not args.dry_run)
    access = fetch_machine_access(machine_ids) if machine_ids and can_ask else {}
    groups = recipient_groups(access)
    summary = {
        "status": "preview_built" if args.dry_run else ("disabled" if not config["enabled"] else "ready"),
        "month": month,
        "subject": subject,
        "corrected": args.corrected,
        "preview_path": str(config["preview_path"]),
        "totals": report["totals"],
        "machine_count": full["machine_count"],
        "sales_source": "ballbox.app",
        # Counts only, like everything printed here: lessee machines ballbox.app does not know, and sales a moved
        # machine made away from the lessee's club (left out of the report).
        "machines_unknown_in_ballbox": sales["counts"]["unknown_machines"],
        "sales_other_club": sales["counts"]["other_club"],
        # Our own app's test purchases (ballbox_sales.TEST_PRODUCT), left out of the report.
        "sales_tests_excluded": sales["counts"]["test_sales"],
        # Counts only: addresses never reach stdout.
        "recipient_count": sum(len(emails) for _, emails in groups) if can_ask else None,
        "recipient_groups": len(groups) if can_ask else None,
        "machines_without_access": sum(1 for machine_id in machine_ids if not (access.get(machine_id) or {}).get("emails")) if can_ask else None,
        "turned_off_count": len(machines_by_email(access, "turned_off")) if can_ask else None,
    }

    if args.dry_run:
        print(json.dumps(json_safe(summary), ensure_ascii=False, indent=2))
        return 0

    if not config["enabled"]:
        print(json.dumps(json_safe({**summary, "status": "disabled"}), ensure_ascii=False, indent=2))
        return 0

    if sales["unknown_machines"]:
        # Its card would say it sold nothing: do not tell the client that.
        print(json.dumps(json_safe({**summary, "status": "unknown_machines"}), ensure_ascii=False, indent=2))
        return 1

    api_key = normalize_text(os.getenv("RESEND_API_KEY"))
    if not api_key:
        raise SystemExit("missing RESEND_API_KEY")

    if preview_to:
        return send_preview(config, api_key, preview_to, subject, full, summary)

    already_sent = load_month_log(SENT_LOG_PATH).get(month)
    if already_sent and not args.force:
        print(json.dumps(json_safe({**summary, "status": "skipped_already_sent", "previously_sent": already_sent}), ensure_ascii=False, indent=2))
        send_telegram(f"⏭️ Reporte mensual {config['lessee_label']} {month} ya se había enviado el {already_sent.get('sent_at', '?')}, se omite (usar --force para reenviar).")
        return 0

    sender = {"sender_name": config["sender_name"], "sender_email": config["sender_email"], "reply_to": config["reply_to"]}
    # One email per person: nobody sees another recipient's address. The Idempotency-Key makes a same-day rerun
    # after a partial failure send only to the ones still missing.
    sent, failed, resend_ids, log = 0, 0, [], []
    ballbox_ids = lambda ids: sorted((access.get(i) or {}).get("ballbox_id") or i for i in ids)

    def send(to: str, rendered: dict[str, Any], key: str, ids: list[str]) -> None:
        nonlocal sent, failed
        entry = {"recipient": to, "subject": subject, "machineIds": ballbox_ids(ids)}
        try:
            result = send_resend_email(api_key, **sender, recipients=[to], subject=subject, text_body=rendered["text"],
                                       html_body=rendered["html"], idempotency_key=f"monthly/{config['lessee']}/{month}{'/corrected' if args.corrected else ''}/{key}/{to}")
            resend_id = result.get("id") if isinstance(result, dict) else None
            resend_ids.append(resend_id)
            sent += 1
            log.append({**entry, "status": "sent", "resendId": resend_id})
        except Exception as exc:
            failed += 1
            print(f"send failed for one recipient: {type(exc).__name__}", file=sys.stderr)
            log.append({**entry, "status": "failed", "error": f"{type(exc).__name__}: {exc}"[:500]})

    # Ballbox's copy: every machine of the lessee.
    for to in config["cc_emails"]:
        send(to, full, "ballbox", machine_ids)
    for group_machines, emails in groups:
        rendered = render_report(config, month, sales, set(group_machines), note=note)
        for to in emails:
            send(to, rendered, "access", list(group_machines))
    for to, ids in machines_by_email(access, "turned_off").items():
        log.append({"recipient": to, "subject": "Reporte mensual (apagado por la persona)", "machineIds": ballbox_ids(ids), "status": "off"})
    report_to_ballbox_log(log)

    status = "sent" if sent and not failed and groups else ("no_recipients" if not groups else "partial" if sent else "failed")
    if status == "sent":
        record_month_log(SENT_LOG_PATH, month, {"sent_at": now_iso(), "resend_ids": resend_ids, "recipient_count": summary["recipient_count"]})
    print(json.dumps(json_safe({**summary, "status": status, "sent": sent, "failed": failed}), ensure_ascii=False, indent=2))
    totals = report["totals"]
    send_telegram(
        f"📧 Reporte mensual {config['lessee_label']} {month}: {status}, {sent} enviados, {failed} fallidos, {summary['recipient_count']} con acceso\n"
        f"Ventas: {totals.get('ventas')} · Monto: ${money(totals.get('monto_total', 0))} · Anomalías: {totals.get('anomaly_count')}"
    )
    return 0 if status == "sent" else 1


def send_preview(config: dict[str, Any], api_key: str, preview_to: str, subject: str, full: dict[str, Any], summary: dict[str, Any]) -> int:
    """The full report (every machine of the lessee) to PREVIEW_RECIPIENT only. Writes no sent log and posts nothing
    to Ballbox's email log, so the month's real send and its guards are untouched."""
    recipients = [preview_to]
    # Printed (stderr: stdout is the JSON summary) before anything is sent, and checked once more.
    print(f"preview recipients: {', '.join(recipients)}", file=sys.stderr)
    if recipients != [PREVIEW_RECIPIENT]:
        print(json.dumps(json_safe({**summary, "status": "preview_recipient_refused"}), ensure_ascii=False, indent=2))
        return 1
    try:
        result = send_resend_email(api_key, sender_name=config["sender_name"], sender_email=config["sender_email"],
                                   reply_to=config["reply_to"], recipients=recipients, subject=subject,
                                   text_body=full["text"], html_body=full["html"])
    except Exception as exc:
        print(f"preview send failed: {type(exc).__name__}", file=sys.stderr)
        print(json.dumps(json_safe({**summary, "status": "failed", "sent": 0, "failed": 1}), ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(json_safe({**summary, "status": "preview_sent", "preview_recipients": recipients, "sent": 1, "failed": 0,
                                "resend_id": result.get("id") if isinstance(result, dict) else None}), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
