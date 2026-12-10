#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
riepilogo_validazioni.py — esiti della validazione dei formati negli AIP

Scopo
  Per gli AIP prodotti dall'ingest (file di stato di archivematica_ingest.py)
  riassume gli eventi PREMIS di tipo "validation" registrati dal microservizio
  "Validate formats" (JHOVE e altri strumenti dell'FPR): quanti file hanno
  esito pass, fail o altro, e per quali formati. Un "fail" non blocca l'ingest
  e non indica un file corrotto: dice che il file non è conforme alla
  specifica del suo formato (caso tipico: JPEG di smartphone, JHOVE
  JPEG-HUL-7). Il file viene conservato com'è.

Da dove legge
  Dal database di Archivematica sulla macchina dell'ingest (MCP, tabelle
  Events e Files), con "sudo mysql": gli stessi eventi che finiscono nel METS,
  letti senza estrarre il METS dagli AIP. La prima versione dello script
  estraeva il METS tramite lo Storage Service: sugli AIP di più GB ogni
  estrazione rilegge l'intero archivio dal bucket (lsar in attesa di I/O per
  minuti), quindi quella strada è stata abbandonata (10/12/2026).

  Il METS di un singolo AIP già scaricato si può ancora analizzare con --mets.

  Sola lettura: solo interrogazioni SELECT.

Uso (sulla macchina dell'ingest, nella cartella dello script)
  python3 riepilogo_validazioni.py                         # tutti gli AIP del file di stato
  python3 riepilogo_validazioni.py --lotti 02 03 103 --out validazioni.csv
  python3 riepilogo_validazioni.py --uuid <aip_uuid> --dettaglio
  python3 riepilogo_validazioni.py --mets METS.<uuid>.xml --dettaglio

  sudo chiede la password dell'utente alla prima interrogazione.
"""

import argparse
import csv
import glob
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NS = {"mets": "http://www.loc.gov/METS/", "premis": "http://www.loc.gov/premis/v3"}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
COLONNE = ["lotto", "doi", "aip_uuid", "pass", "fail", "altro", "non_validi_per_formato"]

# formato dalla nota PREMIS: format="JPEG"; version="1.01"; result=...
SQL_FORMATO = ("SUBSTRING_INDEX(SUBSTRING_INDEX(e.eventOutcomeDetailNote, 'format=\"', -1), '\"', 1)")


# ── File di stato e lotti ─────────────────────────────────────────────────────

def doi_da_cartella(nome: str) -> str:
    """doi_10.13130_RD_UNIMI_ABC -> doi:10.13130/RD_UNIMI/ABC"""
    m = re.match(r"doi_(10\.\d+)_(.+)_([^_]+)$", nome)
    return f"doi:{m.group(1)}/{m.group(2)}/{m.group(3)}" if m else ""


def chiave(doi: str) -> str:
    d = doi.strip()
    for pref in ("https://doi.org/", "http://doi.org/", "doi:"):
        if d.lower().startswith(pref):
            d = d[len(pref):]
    return d.upper()


def mappa_lotti() -> dict:
    """DOI normalizzato -> numero di lotto (es. '03'), dalle liste in lotti/."""
    out = {}
    for f in glob.glob("lotti/dois_lotto_*.txt"):
        n = Path(f).stem.replace("dois_lotto_", "")
        for riga in open(f, encoding="utf-8"):
            if riga.strip() and not riga.lstrip().startswith("#"):
                out[chiave(riga)] = n
    return out


# ── Database ──────────────────────────────────────────────────────────────────

def query(sql: str) -> list:
    """Esegue una SELECT con sudo mysql (output -B: righe separate da tab)."""
    r = subprocess.run(["sudo", "mysql", "-B", "-N", "MCP", "-e", sql],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        sys.exit(f"Errore MySQL: {r.stderr.strip()}")
    return [riga.split("\t") for riga in r.stdout.splitlines() if riga]


def conteggi_db(uuids: list) -> dict:
    lista = ",".join(f"'{u}'" for u in uuids)
    sql = (
        "SELECT f.sipUUID, "
        "SUM(e.eventOutcome='pass'), SUM(e.eventOutcome='fail'), "
        "SUM(e.eventOutcome NOT IN ('pass','fail')) "
        "FROM Events e JOIN Files f ON f.fileUUID = e.fileUUID "
        f"WHERE e.eventType='validation' AND f.sipUUID IN ({lista}) "
        "GROUP BY f.sipUUID"
    )
    out = {}
    for sip, p, fl, a in query(sql):
        out[sip] = {"pass": int(p), "fail": int(fl), "altro": int(a), "per_formato": {}}
    sql = (
        f"SELECT f.sipUUID, {SQL_FORMATO}, COUNT(*) "
        "FROM Events e JOIN Files f ON f.fileUUID = e.fileUUID "
        f"WHERE e.eventType='validation' AND e.eventOutcome<>'pass' AND f.sipUUID IN ({lista}) "
        "GROUP BY f.sipUUID, 2"
    )
    for sip, fmt, n in query(sql):
        out.setdefault(sip, {"pass": 0, "fail": 0, "altro": 0, "per_formato": {}})
        out[sip]["per_formato"][fmt or "?"] = int(n)
    return out


def dettagli_db(uuids: list) -> dict:
    lista = ",".join(f"'{u}'" for u in uuids)
    sql = (
        "SELECT f.sipUUID, e.eventOutcome, "
        "REPLACE(CONVERT(f.originalLocation USING utf8mb4), '%transferDirectory%', ''), "
        "e.eventDetail, REPLACE(e.eventOutcomeDetailNote, '\\n', ' ') "
        "FROM Events e JOIN Files f ON f.fileUUID = e.fileUUID "
        f"WHERE e.eventType='validation' AND e.eventOutcome<>'pass' AND f.sipUUID IN ({lista}) "
        "ORDER BY f.sipUUID, 3"
    )
    out = {}
    for riga in query(sql):
        riga += [""] * (5 - len(riga))
        sip, esito, nome, programma, nota = riga[:5]
        out.setdefault(sip, []).append(
            {"esito": esito, "file": nome, "programma": programma, "nota": nota})
    return out


# ── METS locale ───────────────────────────────────────────────────────────────

def testo(el, path: str) -> str:
    x = el.find(path, NS)
    return (x.text or "").strip() if x is not None else ""


def analizza_mets(xml_bytes: bytes) -> tuple:
    root = ET.fromstring(xml_bytes)
    c = {"pass": 0, "fail": 0, "altro": 0, "per_formato": {}}
    dettagli = []
    for amd in root.findall(".//mets:amdSec", NS):
        nome = testo(amd, ".//premis:originalName").replace("%transferDirectory%", "")
        for ev in amd.findall(".//premis:event", NS):
            if testo(ev, "premis:eventType") != "validation":
                continue
            esito = testo(ev, ".//premis:eventOutcome").lower()
            chiave_esito = esito if esito in ("pass", "fail") else "altro"
            c[chiave_esito] += 1
            if esito != "pass":
                nota = testo(ev, ".//premis:eventOutcomeDetailNote").replace("\n", " ")
                m = re.search(r'format="([^"]*)"', nota)
                fmt = m.group(1) if m else "?"
                c["per_formato"][fmt] = c["per_formato"].get(fmt, 0) + 1
                dettagli.append({"esito": esito, "file": nome, "nota": nota,
                                 "programma": testo(ev, "premis:eventDetailInformation/premis:eventDetail")})
    return c, dettagli


# ── Uscita ────────────────────────────────────────────────────────────────────

def fmt_formati(d: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(d.items()))


def stampa_dettagli(dettagli: list, prefisso: str = "    ") -> None:
    for d in dettagli:
        print(f"{prefisso}{d['esito']:5} | {d['file']}")
        print(f"{prefisso}      | {d['programma'][:150]}")
        print(f"{prefisso}      | {d['nota'][:300]}")


def main():
    ap = argparse.ArgumentParser(description="Riepilogo delle validazioni dei formati negli AIP")
    ap.add_argument("--state-file", default="stato_ingest_39.json")
    ap.add_argument("--lotti", nargs="*", help="limita ai DOI di questi lotti (es. 02 103)")
    ap.add_argument("--uuid", nargs="*", help="limita a questi AIP (UUID)")
    ap.add_argument("--dettaglio", action="store_true", help="elenca i file con esito diverso da pass")
    ap.add_argument("--out", help="CSV di uscita (separatore ;)")
    ap.add_argument("--mets", help="analizza un METS locale invece del database")
    args = ap.parse_args()

    if args.mets:
        c, dettagli = analizza_mets(Path(args.mets).read_bytes())
        print(f"pass={c['pass']} fail={c['fail']} altro={c['altro']}  {fmt_formati(c['per_formato'])}")
        if args.dettaglio:
            stampa_dettagli(dettagli, prefisso="")
        return

    stato = json.load(open(args.state_file, encoding="utf-8"))
    lotti = mappa_lotti()
    voci = []
    for cartella, rec in sorted(stato.items()):
        u = rec.get("aip_uuid") or ""
        if rec.get("status") != "ingested" or not UUID_RE.match(u):
            continue
        doi = doi_da_cartella(cartella)
        lotto = lotti.get(chiave(doi), "")
        if args.lotti and lotto not in args.lotti:
            continue
        if args.uuid and u not in args.uuid:
            continue
        voci.append((lotto, doi, u))
    if not voci:
        sys.exit("Nessun AIP corrispondente nel file di stato.")

    uuids = [u for _, _, u in voci]
    conteggi = conteggi_db(uuids)
    dettagli = dettagli_db(uuids) if args.dettaglio else {}

    tot = {"pass": 0, "fail": 0, "altro": 0}
    tot_formato = {}
    righe = []
    voci.sort(key=lambda v: (v[0].zfill(3), v[1]))
    print(f"AIP esaminati: {len(voci)}\n")
    for lotto, doi, u in voci:
        c = conteggi.get(u, {"pass": 0, "fail": 0, "altro": 0, "per_formato": {}})
        for k in tot:
            tot[k] += c[k]
        for k, v in c["per_formato"].items():
            tot_formato[k] = tot_formato.get(k, 0) + v
        segno = "! " if c["fail"] or c["altro"] else "  "
        print(f"{segno}LOTTO_{lotto or '??':<3} {doi:<32} pass={c['pass']:<6} fail={c['fail']:<4} "
              f"altro={c['altro']:<3} {fmt_formati(c['per_formato'])}")
        if u in dettagli:
            stampa_dettagli(dettagli[u])
        righe.append({"lotto": lotto, "doi": doi, "aip_uuid": u, "pass": c["pass"], "fail": c["fail"],
                      "altro": c["altro"], "non_validi_per_formato": fmt_formati(c["per_formato"])})

    senza = sum(1 for _, _, u in voci if u not in conteggi)
    print("\n== Riepilogo")
    print(f"  AIP esaminati            {len(voci)}")
    print(f"  AIP senza validazioni    {senza}  (formati per cui Archivematica non ha un validatore)")
    print(f"  validazioni pass         {tot['pass']}")
    print(f"  validazioni fail         {tot['fail']}")
    print(f"  validazioni altro        {tot['altro']}")
    if tot_formato:
        print(f"  non validi per formato   {fmt_formati(tot_formato)}")
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLONNE, delimiter=";")
            w.writeheader()
            w.writerows(righe)
        print(f"  Dettaglio in: {args.out}")


if __name__ == "__main__":
    main()
