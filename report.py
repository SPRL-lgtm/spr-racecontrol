"""PDF-Race-Report fuer SPR Racecontrol (reportlab)."""

import os
import re
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer, Table,
                                TableStyle)

AMBER = colors.HexColor("#b8860b")
DARK = colors.HexColor("#14181f")
GRID = colors.HexColor("#c9ccd2")
ROW = colors.HexColor("#f2f3f5")

H1 = ParagraphStyle("h1", fontName="Helvetica-Bold", fontSize=17,
                    textColor=DARK, spaceAfter=2)
SUB = ParagraphStyle("sub", fontName="Helvetica", fontSize=10,
                     textColor=colors.HexColor("#555a63"))
H2 = ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=12,
                    textColor=AMBER, spaceBefore=14, spaceAfter=5)
TD = ParagraphStyle("td", fontName="Helvetica", fontSize=9, leading=12)
TDM = ParagraphStyle("tdm", fontName="Courier", fontSize=9, leading=12)


def _esc(t):
    return (str(t or "").replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def _clock(t):
    t = max(0, int(t or 0))
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def _table(headers, rows, widths):
    if not rows:
        rows = [[Paragraph("– keine Einträge –", TD)] +
                [""] * (len(headers) - 1)]
    data = [headers] + rows
    t = Table(data, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), DARK),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9),
        ("FONT", (0, 1), (-1, -1), "Helvetica", 9),
        ("GRID", (0, 0), (-1, -1), 0.4, GRID),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, ROW]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return t


def build_report(state, out_dir):
    """Erzeugt das PDF aus dem RaceState, gibt den Dateipfad zurueck."""
    with state.lock:
        session = dict(state.session)
        drivers = sorted(state.drivers.values(),
                         key=lambda d: (d.get("position") or 999))
        events = list(state.events)
        penalties = [dict(p) for p in state.penalties]
        messages = [dict(m) for m in state.messages]

    track = session.get("track") or "Unbekannte Strecke"
    safe_track = re.sub(r"[^A-Za-z0-9]+", "-", track).strip("-")[:40]
    fname = f"SPR-Racereport_{safe_track}_{datetime.now():%Y-%m-%d_%H%M}.pdf"
    path = os.path.join(out_dir, fname)

    doc = SimpleDocTemplate(path, pagesize=A4,
                            leftMargin=16 * mm, rightMargin=16 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm,
                            title="SPR Race Report")
    el = []
    el.append(Paragraph("SNAIL PACE RACING — RACE REPORT", H1))
    dur = _clock(session.get("session_time"))
    laps = session.get("leader_lap")
    laps_total = session.get("laps_total")
    lapstr = f" · {laps}{'/' + str(laps_total) if laps_total else ''} Runden" if laps else ""
    el.append(Paragraph(
        f"{track} · {session.get('session_type', '')} · "
        f"{datetime.now():%d.%m.%Y %H:%M} · Dauer {dur}{lapstr} · "
        f"{len(drivers)} Fahrer", SUB))
    el.append(Spacer(1, 6))

    # --- Flaggenphasen (mit Dauer durch Paarung GESETZT/aufgehoben) ---
    el.append(Paragraph("Flaggenphasen", H2))
    open_flags, rows = {}, []
    for e in events:
        if e["type"] != "flag":
            continue
        m = re.match(r"(.+?) (GESETZT|aufgehoben)$", e["text"])
        if not m:
            continue
        label, action = m.group(1), m.group(2)
        if action == "GESETZT":
            open_flags[label] = e
            rows.append([_clock(e["session_time"]),
                         str(e.get("lap") if e.get("lap") is not None else "–"), label, "gesetzt", ""])
        else:
            start = open_flags.pop(label, None)
            dur_s = (f"{int(e['session_time'] - start['session_time'])} s"
                     if start else "")
            rows.append([_clock(e["session_time"]),
                         str(e.get("lap") if e.get("lap") is not None else "–"), label, "aufgehoben", dur_s])
    el.append(_table(["Zeit", "Rd.", "Flagge", "Aktion", "Phasendauer"],
                     rows, [22 * mm, 12 * mm, 72 * mm, 28 * mm, 28 * mm]))

    # --- Strafen mit Status ---
    el.append(Paragraph("Strafen (Vergabe & Absitzung)", H2))
    rows = []
    for p in penalties:
        given = (f"Rd {p['given_lap'] if p['given_lap'] is not None else '?'} · {p['given_clock']} · "
                 f"t={_clock(p['given_time'])}")
        if p["status"] == "erledigt":
            status = (f"abgesessen: Rd {p['done_lap'] if p['done_lap'] is not None else '?'} · "
                      f"{p['done_clock']} · t={_clock(p['done_time'])}"
                      + (f" · {p['done_where']}" if p.get("done_where") else ""))
        elif p["status"] == "gelöscht":
            status = (f"gelöscht: Rd {p['done_lap'] if p['done_lap'] is not None else '?'} · "
                      f"{p['done_clock']}")
        else:
            status = "OFFEN bei Report-Erstellung"
        rows.append([f"#{p['car']}", Paragraph(_esc(p.get("name") or ""), TD),
                     Paragraph(_esc(p["kind"]) +
                               (f" – Grund: {_esc(p['reason'])}"
                                if p.get("reason") else ""), TD),
                     Paragraph(_esc(given), TDM),
                     Paragraph(_esc(status), TDM)])
    el.append(_table(["#", "Fahrer", "Strafe", "Vergeben", "Status"],
                     rows, [12 * mm, 34 * mm, 26 * mm, 45 * mm, 45 * mm]))

    # --- Nachrichten an Fahrer ---
    el.append(Paragraph("Nachrichten an Fahrer (mit Bestätigung)", H2))
    rows = []
    for m in messages:
        sent = (f"Rd {m['sent_lap'] if m['sent_lap'] is not None else '?'} · "
                f"{m['sent_clock']} · t={_clock(m['sent_time'])}")
        status = (f"bestätigt {m['ack_clock']}" if m["status"] == "bestätigt"
                  else "OHNE Bestätigung")
        rows.append([f"#{m['car']}", Paragraph(_esc(m.get("name") or ""), TD),
                     Paragraph(_esc(m["text"]), TD),
                     Paragraph(_esc(sent), TDM), Paragraph(_esc(status), TDM)])
    el.append(_table(["#", "Fahrer", "Nachricht", "Gesendet", "Status"],
                     rows, [12 * mm, 30 * mm, 55 * mm, 40 * mm, 25 * mm]))

    # --- Race-Control-Aktionen ---
    el.append(Paragraph("Race-Control-Aktionen (Strafen & Nachrichten)", H2))
    rows = [[_clock(e["session_time"]), str(e.get("lap") if e.get("lap") is not None else "–"),
             f"#{e['car']}" if e.get("car") else "–",
             Paragraph(_esc(e["text"].replace("Race Control: ", "")), TDM)]
            for e in events if e["type"] == "command"]
    el.append(_table(["Zeit", "Rd.", "Auto", "Befehl / Nachricht"],
                     rows, [22 * mm, 12 * mm, 18 * mm, 110 * mm]))

    # --- Auto-Flaggen ---
    el.append(Paragraph("Auto-Flaggen (Schwarz / Meatball / DQ / Blau)", H2))
    rows = [[_clock(e["session_time"]), str(e.get("lap") if e.get("lap") is not None else "–"),
             f"#{e['car']}" if e.get("car") else "–",
             Paragraph(_esc(e["text"]), TD)]
            for e in events if e["type"] == "car_flag"]
    el.append(_table(["Zeit", "Rd.", "Auto", "Ereignis"],
                     rows, [22 * mm, 12 * mm, 18 * mm, 110 * mm]))

    # --- Abfluege / Off-Track / stehende Autos ---
    el.append(Paragraph("Abflüge / Off-Track / stehende Autos (live erkannt)", H2))
    rows = [[_clock(e["session_time"]),
             str(e.get("lap") if e.get("lap") is not None else "–"),
             f"#{e['car']}" if e.get("car") else "–",
             Paragraph(_esc(e["text"]), TD)]
            for e in events if e["type"] in ("offtrack", "stopped")]
    el.append(_table(["Zeit", "Rd.", "Auto", "Ereignis"],
                     rows, [22 * mm, 12 * mm, 18 * mm, 110 * mm]))

    # --- Incidents pro Fahrer ---
    el.append(Paragraph("Incidents pro Fahrer", H2))
    inc_by_car = {}
    for e in events:
        if e["type"] == "incident" and e.get("car"):
            inc_by_car.setdefault(e["car"], []).append(e)
    rows = []
    for d in sorted(drivers, key=lambda x: -(x.get("incidents") or 0)):
        evs = inc_by_car.get(d["number"], [])
        verlauf = ", ".join(
            f"Rd {e.get('lap') if e.get('lap') is not None else '?'}: "
            f"{re.search(r'\+(\d+)x', e['text']).group(0) if re.search(r'\+(\d+)x', e['text']) else '+?'}"
            for e in evs) or "–"
        inc = d.get("incidents")
        rows.append([f"#{d['number']}", Paragraph(_esc(d["name"]), TD),
                     "–" if inc is None else f"{inc}x",
                     Paragraph(_esc(verlauf), TD)])
    el.append(_table(["#", "Fahrer", "Gesamt", "Verlauf (Runde: Zuwachs)"],
                     rows, [14 * mm, 52 * mm, 16 * mm, 80 * mm]))

    # --- Boxenstopps ---
    el.append(Paragraph("Boxenstopps", H2))
    pit_by_car = {}
    for e in events:
        if e["type"] == "pit" and "Box rein" in e["text"] and e.get("car"):
            pit_by_car.setdefault(e["car"], []).append(e.get("lap") or "?")
    rows = []
    for d in drivers:
        stops = pit_by_car.get(d["number"], [])
        if stops:
            rows.append([f"#{d['number']}", Paragraph(_esc(d["name"]), TD),
                         str(len(stops)),
                         ", ".join(f"Rd {l}" for l in stops)])
    el.append(_table(["#", "Fahrer", "Stopps", "Runden"],
                     rows, [14 * mm, 60 * mm, 16 * mm, 72 * mm]))

    # --- Ergebnis / Grid am Ende ---
    el.append(Paragraph("Stand bei Report-Erstellung", H2))
    rows = [[str(d.get("position") or "–"), f"#{d['number']}",
             Paragraph(_esc(d["name"]), TD), str(d.get("lap") or 0),
             "–" if d.get("incidents") is None else f"{d.get('incidents')}x"]
            for d in drivers]
    el.append(_table(["P", "#", "Fahrer", "Runden", "Incidents"],
                     rows, [10 * mm, 14 * mm, 90 * mm, 20 * mm, 28 * mm]))

    doc.build(el)
    return path
