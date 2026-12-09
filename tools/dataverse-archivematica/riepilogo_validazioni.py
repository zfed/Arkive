#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
riepilogo_validazioni.py — esiti della validazione dei formati negli AIP

Scopo
  Per gli AIP prodotti dall'ingest (file di stato di archivematica_ingest.py)
  legge il METS dallo Storage Service e riassume gli eventi PREMIS di tipo
  "validation" registrati dal microservizio "Validate formats" (JHOVE e
  altri strumenti dell'FPR): quanti file hanno esito pass, fail o altro, e per
  quali formati. Un "fail" non blocca l'ingest e non indica un file corrotto:
  dice che il file non è conforme alla specifica del suo formato (caso tipico:
  JPEG di smartphone, JHOVE JPEG-HUL-7). Il file viene conservato com'è.

  Sola lettura: interroga lo Storage Service, non modifica nulla.

Uso
  # tutti gli AIP del file di stato
  python3 riepilogo_validazioni.py --state-file stato_ingest_39.json

  # solo i DOI di alcuni lotti, con CSV
  python3 riepilogo_validazioni.py --lotti 02 03 103 --out validazioni_tornata1.csv

  # un solo AIP, con l'elenco dei file non validi
  python3 riepilogo_validazioni.py --uuid <aip_uuid> --dettaglio

  # un METS già scaricato
  python3 riepilogo_validazioni.py --mets METS.<uuid>.xml --dettaglio

Configurazione (.env, come archivematica_ingest.py)
  SS_URL, SS_USER, SS_API_KEY, SSL_VERIFY

  Lo script parla solo con lo Storage Service indicato in SS_URL e ignora le
  variabili di proxy (http_proxy, no_proxy): un no_proxy incompleto non può
  far passare le richieste dal proxy d'ateneo.
"""

import argparse
import csv
import glob
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

import requests
import urllib3

NS = {"mets": "http://www.loc.gov/METS/", "premis": "http://www.loc.gov/premis/v3"}
TIMEOUT = 120
PAUSA = 0.2
ESTENSIONI = (".tar.gz", ".tar.bz2", ".7z", ".tar", ".zip")

COLONNE = ["lotto", "doi", "aip_uuid", "aip_nome", "pass", "fail", "altro",
           "fail_per_formato", "errore"]


def _load_dotenv(env_file: str = ".env") -> None:
    if not os.path.isfile(env_file):
        return
    with open(env_file, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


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
    """DOI normalizzato -> numero di lotto (stringa, es. '03'), dalle liste in lotti/."""
    out = {}
    for f in glob.glob("lotti/dois_lotto_*.txt"):
        n = Path(f).stem.replace("dois_lotto_", "")
        for riga in open(f, encoding="utf-8"):
            if riga.strip() and not riga.lstrip().startswith("#"):
                out[chiave(riga)] = n
    return out


def testo(el, path: str) -> str:
    x = el.find(path, NS)
    return (x.text or "").strip() if x is not None else ""


def analizza_mets(xml_bytes: bytes) -> dict:
    """Conta gli esiti degli eventi di validazione e raccoglie i file non validi."""
    root = ET.fromstring(xml_bytes)
    esiti = {"pass": 0, "fail": 0, "altro": 0}
    per_formato = {}
    dettagli = []
    for amd in root.findall(".//mets:amdSec", NS):
        nome = testo(amd, ".//premis:originalName").replace("%transferDirectory%", "")
        for ev in amd.findall(".//premis:event", NS):
            if testo(ev, "premis:eventType") != "validation":
                continue
            esito = testo(ev, ".//premis:eventOutcome").lower()
            if esito not in ("pass", "fail"):
                esito = "altro"
            esiti[esito] += 1
            if esito != "pass":
                nota = testo(ev, ".//premis:eventOutcomeDetailNote").replace("\n", " ")
                m = re.search(r'format="([^"]*)"', nota)
                fmt = m.group(1) if m else "?"
                per_formato[fmt] = per_formato.get(fmt, 0) + 1
                dettagli.append({
                    "esito": esito,
                    "file": nome,
                    "programma": testo(ev, "premis:eventDetailInformation/premis:eventDetail"),
                    "nota": nota,
                })
    return {"esiti": esiti, "per_formato": per_formato, "dettagli": dettagli}


class StorageService:
    def __init__(self, url: str, user: str, key: str, verify: bool):
        self.url = url.rstrip("/")
        self.s = requests.Session()
        self.s.trust_env = False          # niente proxy: lo SS è sulla rete interna
        self.s.verify = verify
        self.s.headers["Authorization"] = f"ApiKey {user}:{key}"

    def _get(self, path: str) -> requests.Response:
        ultimo = None
        for tentativo in range(3):
            try:
                r = self.s.get(f"{self.url}{path}", timeout=TIMEOUT)
                if r.status_code < 500:
                    return r
                ultimo = f"HTTP {r.status_code}"
            except requests.exceptions.RequestException as e:
                ultimo = str(e)
            time.sleep(5 * (tentativo + 1))
        raise RuntimeError(ultimo)

    def nome_aip(self, uuid: str) -> str:
        """Nome del pacchetto (senza estensione) dal current_path del record."""
        r = self._get(f"/api/v2/file/{uuid}/")
        if r.status_code != 200:
            raise RuntimeError(f"record AIP: HTTP {r.status_code}")
        rec = r.json()
        if rec.get("status") != "UPLOADED":
            raise RuntimeError(f"stato AIP {rec.get('status')}")
        base = rec.get("current_path", "").rstrip("/").split("/")[-1]
        for ext in ESTENSIONI:
            if base.endswith(ext):
                return base[: -len(ext)]
        return base

    def mets(self, uuid: str, nome: str) -> bytes:
        rel = quote(f"{nome}/data/METS.{uuid}.xml")
        r = self._get(f"/api/v2/file/{uuid}/extract_file/?relative_path_to_file={rel}")
        if r.status_code != 200:
            raise RuntimeError(f"estrazione METS: HTTP {r.status_code}")
        return r.content


def stampa_dettagli(dettagli: list, prefisso: str = "    ") -> None:
    for d in dettagli:
        print(f"{prefisso}{d['esito']:5} | {d['file']}")
        print(f"{prefisso}      | {d['programma'][:150]}")
        print(f"{prefisso}      | {d['nota'][:300]}")


def main():
    _load_dotenv()
    ap = argparse.ArgumentParser(description="Riepilogo delle validazioni dei formati negli AIP")
    ap.add_argument("--state-file", default="stato_ingest_39.json")
    ap.add_argument("--lotti", nargs="*", help="limita ai DOI di questi lotti (es. 02 103)")
    ap.add_argument("--uuid", nargs="*", help="limita a questi AIP (UUID)")
    ap.add_argument("--mets", help="analizza un METS locale invece di interrogare lo SS")
    ap.add_argument("--dettaglio", action="store_true", help="elenca i file con esito diverso da pass")
    ap.add_argument("--out", help="CSV di uscita (separatore ;)")
    ap.add_argument("--mets-dir", help="salva qui una copia di ogni METS scaricato")
    args = ap.parse_args()

    if args.mets:
        res = analizza_mets(Path(args.mets).read_bytes())
        e = res["esiti"]
        print(f"pass={e['pass']} fail={e['fail']} altro={e['altro']}  "
              f"{', '.join(f'{k}={v}' for k, v in sorted(res['per_formato'].items()))}")
        if args.dettaglio:
            stampa_dettagli(res["dettagli"], prefisso="")
        return

    ss_url, ss_user, ss_key = (os.environ.get(k, "") for k in ("SS_URL", "SS_USER", "SS_API_KEY"))
    if not (ss_url and ss_user and ss_key):
        sys.exit("Errore: servono SS_URL, SS_USER e SS_API_KEY (nel .env o nell'ambiente)")
    verify = os.environ.get("SSL_VERIFY", "true").lower() not in ("false", "0", "no")
    if not verify:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    ss = StorageService(ss_url, ss_user, ss_key, verify)

    stato = json.load(open(args.state_file, encoding="utf-8"))
    lotti = mappa_lotti()
    voci = []
    for cartella, rec in sorted(stato.items()):
        if rec.get("status") != "ingested" or not rec.get("aip_uuid"):
            continue
        doi = doi_da_cartella(cartella)
        lotto = lotti.get(chiave(doi), "")
        if args.lotti and lotto not in args.lotti:
            continue
        if args.uuid and rec["aip_uuid"] not in args.uuid:
            continue
        voci.append((lotto, doi, rec["aip_uuid"]))

    if not voci:
        sys.exit("Nessun AIP corrispondente nel file di stato.")
    if args.mets_dir:
        os.makedirs(args.mets_dir, exist_ok=True)

    righe = []
    tot = {"pass": 0, "fail": 0, "altro": 0}
    tot_formato = {}
    n_err = 0
    print(f"AIP da esaminare: {len(voci)}  (Storage Service {ss.url})\n")
    for i, (lotto, doi, uuid) in enumerate(voci, start=1):
        riga = {"lotto": lotto, "doi": doi, "aip_uuid": uuid, "aip_nome": "",
                "pass": "", "fail": "", "altro": "", "fail_per_formato": "", "errore": ""}
        try:
            nome = ss.nome_aip(uuid)
            riga["aip_nome"] = nome
            xml = ss.mets(uuid, nome)
            if args.mets_dir:
                Path(args.mets_dir, f"METS.{uuid}.xml").write_bytes(xml)
            res = analizza_mets(xml)
            e = res["esiti"]
            riga["pass"], riga["fail"], riga["altro"] = e["pass"], e["fail"], e["altro"]
            riga["fail_per_formato"] = ", ".join(f"{k}={v}" for k, v in sorted(res["per_formato"].items()))
            for k in tot:
                tot[k] += e[k]
            for k, v in res["per_formato"].items():
                tot_formato[k] = tot_formato.get(k, 0) + v
            segno = "  " if e["fail"] == 0 and e["altro"] == 0 else "! "
            print(f"[{i}/{len(voci)}] {segno}LOTTO_{lotto or '??'} {doi}  pass={e['pass']} fail={e['fail']} "
                  f"altro={e['altro']}  {riga['fail_per_formato']}", flush=True)
            if args.dettaglio and res["dettagli"]:
                stampa_dettagli(res["dettagli"])
        except Exception as ex:          # noqa: BLE001 — un AIP non deve fermare il riepilogo
            n_err += 1
            riga["errore"] = str(ex)[:300]
            print(f"[{i}/{len(voci)}] ERRORE LOTTO_{lotto or '??'} {doi} {uuid}: {riga['errore']}", flush=True)
        righe.append(riga)
        time.sleep(PAUSA)

    print("\n== Riepilogo")
    print(f"  AIP esaminati          {len(voci) - n_err}")
    print(f"  AIP con errori lettura {n_err}")
    print(f"  validazioni pass       {tot['pass']}")
    print(f"  validazioni fail       {tot['fail']}")
    print(f"  validazioni altro      {tot['altro']}")
    if tot_formato:
        print("  non valide per formato " + ", ".join(f"{k}={v}" for k, v in sorted(tot_formato.items())))

    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLONNE, delimiter=";")
            w.writeheader()
            w.writerows(righe)
        print(f"  Dettaglio in: {args.out}")


if __name__ == "__main__":
    main()
