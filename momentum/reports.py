"""Operational metrics and internal alerts for the simulated inbox."""
import re
import secrets
import csv
from datetime import date, datetime, time, timedelta, timezone
from io import StringIO
from zoneinfo import ZoneInfo

from .store import digest, now

BOGOTA = ZoneInfo("America/Bogota")


def messaging_queue(db, tenant):
    inbound = db.execute("""
        SELECT count(*) FROM events WHERE tenant=? AND state='queued'
    """, (tenant,)).fetchone()[0]
    outgoing = {row["state"]: row["total"] for row in db.execute("""
        SELECT state,count(*) AS total FROM outbound
        WHERE tenant=? AND state IN ('pending','sending','uncertain','failed') GROUP BY state
    """, (tenant,))}
    failed = db.execute("""
        SELECT count(*) FROM events WHERE tenant=? AND state='failed'
    """, (tenant,)).fetchone()[0]
    return {
        "entrantes_pendientes": inbound,
        "salientes_pendientes": outgoing.get("pending", 0),
        "en_envio": outgoing.get("sending", 0),
        "envios_inciertos": outgoing.get("uncertain", 0),
        "fallos": failed + outgoing.get("failed", 0),
    }


def record(db, tenant, key, metric, channel, *, location="", amount=0, at=None):
    db.execute("""
        INSERT OR IGNORE INTO operational_metrics(tenant,key,metric,channel,location,amount,recorded)
        VALUES(?,?,?,?,?,?,?)
    """, (tenant, key, metric, channel, location, amount, now() if at is None else at))


def record_conversation(db, store, tenant, event, before, after, sale, result):
    if store.mode != "sim":
        return
    channel = event["kind"] if event["kind"] in {"web", "instagram", "facebook"} else "whatsapp"
    event_key = event["key"]
    if after == "team" and before != "team":
        record(db, tenant, "handoff:" + event_key, "derivado", channel)
        reason = db.execute("SELECT reason FROM chats WHERE tenant=? AND sender=?",
                            (tenant, event["sender"])).fetchone()["reason"]
        if reason and reason.startswith("posventa_"):
            record(db, tenant, "post-sale:" + event_key, reason, channel)
    if after == "sale_name" and before != "sale_name":
        day = datetime.fromtimestamp(now(), BOGOTA).date()
        key = digest(store.secret, f"lead:{tenant}:{day}:{event['sender']}")
        record(db, tenant, "lead:" + key, "interesado", channel)
    if sale and result and result[0] == "sale" and result[1] and after == "idle":
        lines = sale["lineas"]
        record(db, tenant, "sale:" + sale["checkout"], "pedido_creado", channel,
               location=lines[0]["sede"], amount=sum(line["precio"] * line["cantidad"] for line in lines))


def store_verified_payments(store, tenant, day, entries):
    if store.mode != "sim":
        raise ValueError("El reporte de pagos solo se importa en simulación")
    parsed_day = date.fromisoformat(day)
    if parsed_day.isoformat() != day:
        raise ValueError("Fecha inválida")
    rows = []
    ids = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Pago de prueba inválido")
        order, channel, location, kind = (entry.get(k) for k in ("pedido", "canal", "sede", "tipo"))
        goods, freight, cash = (entry.get(k) for k in ("prendas_cop", "flete_cop", "recaudo_pendiente_cop"))
        try:
            recorded = datetime.strptime(entry["registrado_en"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Fecha de pago inválida") from error
        if (type(order) is not int or order < 1 or order in ids or recorded.astimezone(BOGOTA).date() != parsed_day
                or channel not in ("panel", "whatsapp", "instagram", "facebook", "web")
                or location not in ("", "principal", "la 14") or kind not in ("compra_pagada", "solo_flete_pagado")
                or not all(type(value) is int and 0 <= value <= 999999999 for value in (goods, freight, cash))
                or (kind == "compra_pagada" and (goods == 0 or cash != 0))
                or (kind == "solo_flete_pagado" and (goods != 0 or cash == 0))):
            raise ValueError("Pago de prueba inválido o duplicado")
        ids.add(order)
        rows.append((tenant, day, order, int(recorded.timestamp()), channel, location, kind, goods, freight, cash))
    with store.transaction() as db:
        by_order = {row[2]: row for row in rows}
        refunded = db.execute("""
            SELECT order_id,sum(goods) AS goods FROM verified_panel_refunds
            WHERE tenant=? AND payment_day=? GROUP BY order_id
        """, (tenant, day)).fetchall()
        if any(row["order_id"] not in by_order or row["goods"] > by_order[row["order_id"]][7] for row in refunded):
            raise ValueError("El corte reemplazaría un cobro con devoluciones verificadas")
        db.execute("DELETE FROM verified_panel_payments WHERE tenant=? AND day=?", (tenant, day))
        db.executemany("INSERT INTO verified_panel_payments VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def import_verified_refunds(store, tenant, entries):
    if store.mode != "sim" or not isinstance(entries, list) or len(entries) > 1000:
        raise ValueError("Se requiere una lista de hasta 1.000 devoluciones de prueba")
    inserted = 0
    with store.transaction() as db:
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("Devolución de prueba inválida")
            movement, order, amount = (entry.get(key) for key in ("movimiento", "pedido", "mercancia_cop"))
            try:
                stamp = datetime.fromisoformat(entry["registrada_en"])
                if stamp.utcoffset() is None:
                    raise ValueError("La fecha debe incluir zona horaria")
            except (TypeError, KeyError, ValueError) as error:
                raise ValueError("Fecha de devolución inválida") from error
            if (not isinstance(movement, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", movement)
                    or type(order) is not int or order <= 0 or type(amount) is not int or not 0 < amount <= 999999999
                    or entry.get("estado") != "confirmada"):
                raise ValueError("Devolución de mercancía inválida o pendiente de verificación")
            recorded = int(stamp.timestamp())
            day = stamp.astimezone(BOGOTA).date().isoformat()
            previous = db.execute("""
                SELECT order_id,recorded,day,goods FROM verified_panel_refunds WHERE tenant=? AND movement=?
            """, (tenant, movement)).fetchone()
            if previous:
                if tuple(previous) != (order, recorded, day, amount):
                    raise ValueError("El movimiento ya existe con datos distintos")
                continue
            payments = db.execute("""
                SELECT day,goods,recorded FROM verified_panel_payments
                WHERE tenant=? AND order_id=? AND kind='compra_pagada' AND recorded<=?
                LIMIT 2
            """, (tenant, order, recorded)).fetchall()
            if len(payments) != 1:
                raise ValueError("La devolución requiere un único cobro de mercancía verificado")
            payment = payments[0]
            refunded = db.execute("""
                SELECT COALESCE(sum(goods),0) FROM verified_panel_refunds
                WHERE tenant=? AND payment_day=? AND order_id=?
            """, (tenant, payment["day"], order)).fetchone()[0]
            if refunded + amount > payment["goods"]:
                raise ValueError("La devolución supera la mercancía cobrada")
            db.execute("INSERT INTO verified_panel_refunds VALUES(?,?,?,?,?,?,?)",
                       (tenant, movement, order, payment["day"], recorded, day, amount))
            inserted += 1
    return inserted


def daily_report(db, tenant, day=None):
    day = date.fromisoformat(day) if day is not None else datetime.now(BOGOTA).date()
    start = datetime.combine(day, time.min, BOGOTA)
    end = datetime.combine(day + timedelta(days=1), time.min, BOGOTA)
    metrics = [dict(row) for row in db.execute("""
        SELECT channel AS canal,location AS sede,metric AS indicador,count(*) AS cantidad,
               sum(amount) AS valor_pedidos_cop
        FROM operational_metrics WHERE tenant=? AND recorded>=? AND recorded<?
        GROUP BY channel,location,metric ORDER BY channel,location,metric
    """, (tenant, int(start.timestamp()), int(end.timestamp())))]
    payments = [dict(row) for row in db.execute("""
        SELECT channel AS canal, location AS sede, kind AS tipo, count(*) AS cantidad,
               sum(goods) AS prendas_cop, sum(freight) AS flete_cop, sum(cash_on_delivery) AS recaudo_pendiente_cop
        FROM verified_panel_payments WHERE tenant=? AND day=?
        GROUP BY channel,location,kind ORDER BY channel,location,kind
    """, (tenant, day.isoformat()))]
    refunds = [dict(row) for row in db.execute("""
        SELECT payment.channel AS canal,payment.location AS sede,count(*) AS cantidad,
               sum(refund.goods) AS mercancia_cop
        FROM verified_panel_refunds refund JOIN verified_panel_payments payment
          ON payment.tenant=refund.tenant AND payment.day=refund.payment_day AND payment.order_id=refund.order_id
        WHERE refund.tenant=? AND refund.day=?
        GROUP BY payment.channel,payment.location ORDER BY payment.channel,payment.location
    """, (tenant, day.isoformat()))]
    return {"fecha": day.isoformat(), "zona": "America/Bogota", "indicadores": metrics, "pagos": payments,
            "devoluciones": refunds,
            "caja_neta_cop": sum(row["prendas_cop"]+row["flete_cop"] for row in payments)
                            - sum(row["mercancia_cop"] for row in refunds)}


def daily_report_csv(report):
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("fecha", "canal", "sede", "indicador", "cantidad", "valor_pedidos_cop",
                     "prendas_cop", "flete_cop", "recaudo_pendiente_cop"))
    for row in report["indicadores"]:
        writer.writerow((report["fecha"], row["canal"], row["sede"], row["indicador"],
                         row["cantidad"], row["valor_pedidos_cop"], "", "", ""))
    for row in report["pagos"]:
        writer.writerow((report["fecha"], row["canal"], row["sede"], row["tipo"], row["cantidad"],
                         "", row["prendas_cop"], row["flete_cop"], row["recaudo_pendiente_cop"]))
    for row in report["devoluciones"]:
        writer.writerow((report["fecha"], row["canal"], row["sede"], "devolucion_mercancia", row["cantidad"],
                         "", -row["mercancia_cop"], "", ""))
    return output.getvalue().encode("utf-8-sig")


def queue_internal_alert(store, tenant, recipient, *, at=None):
    if store.mode != "sim" or not re.fullmatch(r"[1-9][0-9]{6,14}", recipient):
        raise ValueError("Usá un destinatario interno ficticio en modo de prueba")
    at = now() if at is None else at
    with store.transaction() as db:
        activity = db.execute("""
            WITH candidates AS (
                SELECT key,channel,recorded,'interesado' AS type FROM operational_metrics
                    WHERE tenant=? AND metric='interesado' AND recorded BETWEEN ? AND ?
                UNION ALL
                SELECT 'panel-paid:' || order_id,channel,recorded,'compra_pagada'
                    FROM verified_panel_payments
                    WHERE tenant=? AND kind='compra_pagada' AND recorded BETWEEN ? AND ?
            )
            SELECT key,channel,type FROM candidates
            WHERE NOT EXISTS (SELECT 1 FROM settings WHERE tenant=? AND paused=1)
              AND NOT EXISTS (SELECT 1 FROM internal_alerts WHERE tenant=? AND activity=candidates.key)
            ORDER BY recorded,key LIMIT 1
        """, (tenant, at-86400, at, tenant, at-86400, at, tenant, tenant)).fetchone()
        if not activity:
            return False
        seq = db.execute("""
            INSERT INTO events(tenant,key,kind,state) VALUES(?,?,'internal_alert','done') RETURNING seq
        """, (tenant, "internal:" + secrets.token_hex(16))).fetchone()["seq"]
        channel = {"whatsapp": "WhatsApp", "instagram": "Instagram", "facebook": "Facebook Messenger", "web": "web", "panel": "panel"}[activity["channel"]]
        if activity["type"] == "compra_pagada":
            body = f"Momentum Pruebas: el panel registró el pago completo de una compra del canal {channel}."
        else:
            body = f"Momentum Pruebas: un cliente inició el cierre de compra por {channel}. Revisá la bandeja."
        db.execute("INSERT INTO outbound(event,tenant,sender,body,state) VALUES(?,?,?,?,'fake')",
                   (seq, tenant, recipient, body))
        db.execute("INSERT INTO internal_alerts VALUES(?,?)", (tenant, activity["key"]))
        return True
