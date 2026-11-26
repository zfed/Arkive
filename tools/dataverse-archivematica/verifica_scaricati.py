#!/usr/bin/env python3
# =============================================================================
# verifica_scaricati.py  —  sola lettura
#
# Progetto Arkive — Università degli Studi di Milano
#
# SCOPO
#   Verificare i pacchetti scaricati da Dataverse (LOTTO_NN/doi_*) confrontando
#   ogni file conservato con quanto dichiara Dataverse, e spiegare le differenze
#   di dimensione rispetto a un confronto "a totale" (es. il CSV del team
#   Dataverse: dimensione online contro dimensione della cartella).
#
#   Per ogni DOI:
#     - legge i files.json di tutte le versioni del pacchetto e ricava i
#       contenuti effettivamente conservati (percorso_contenuto);
#     - interroga l'API (/versions) e confronta la dimensione di ogni file su
#       disco con quella attesa (originalFileSize per gli originali dei file
#       tabellari, filesize per gli altri);
#     - segnala voci senza contenuto (download fallito), file di dati su disco
#       non citati da nessun manifest, versioni pubblicate dopo il download o
#       non piu' pubblicate;
#     - riporta i totali utili a spiegare il confronto a totale: byte dei dati,
#       byte dei metadati, numero di major, dimensione dell'ultima versione.
#
#   Non scrive nulla nei pacchetti e non modifica Dataverse.
#
# USO
#   cd tools/dataverse-archivematica
#   python3 verifica_scaricati.py --ts '<transfer_source>' \
#       [--csv-dv out.csv] [--out verifica_scaricati.csv] [--doi DOI ...] [--md5]
#
#   --csv-dv : CSV del team Dataverse (separatore ';', colonne dataverseId,
#              dataverseSize, fileSytemSize), per affiancare i loro valori.
#   --md5    : ricalcola anche l'MD5 di ogni contenuto (LENTO: legge tutti i
#              file; da usare su pochi DOI con --doi, o di notte).
#
# Parametri letti dal .env della cartella corrente: DATAVERSE_API_KEY,
# DATAVERSE_SSL_VERIFY (le variabili gia' esportate hanno la precedenza).
# =============================================================================

import argparse
import csv
import glob
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

BASE_URL = "https://dataverse.unimi.it"
PAUSA    = 0.5      # secondi tra un DOI e l'altro (cortesia verso Dataverse)
TIMEOUT  = 120
RETRIES  = 3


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
    if not m:
        return ""
    return f"doi:{m.group(1)}/{m.group(2)}/{m.group(3)}"


def chiave(doi: str) -> str:
    """Forma normalizzata per i confronti: 10.13130/RD_UNIMI/ABC (maiuscolo)."""
    d = doi.strip()
    for pref in ("https://doi.org/", "http://doi.org/", "doi:"):
        if d.lower().startswith(pref):
            d = d[len(pref):]
    return d.upper()


def vtag(v: dict) -> str:
    return f"v{v.get('versionNumber') or 0}.{v.get('versionMinorNumber') or 0}"


def get_versioni(doi: str, sess: requests.Session) -> list:
    url = f"{BASE_URL}/api/datasets/:persistentId/versions"
    ultimo = None
    for t in range(1, RETRIES + 1):
        try:
            r = sess.get(url, params={"persistentId": doi}, timeout=TIMEOUT)
            if r.status_code == 200:
                return r.json().get("data", [])
            ultimo = f"HTTP {r.status_code}"
            if r.status_code == 404:
                break
        except requests.exceptions.RequestException as e:
            ultimo = str(e)
        time.sleep(5 * t)
    raise RuntimeError(ultimo)


def dimensione_attesa(df: dict, rappr: str):
    if rappr == "originale":
        return df.get("originalFileSize")
    return df.get("filesize") or df.get("fileSize")


def md5_file(p: Path) -> str:
    h = hashlib.md5()
    with open(p, "rb") as f:
        for blocco in iter(lambda: f.read(1 << 20), b""):
            h.update(blocco)
    return h.hexdigest()


def leggi_csv_dv(path: str) -> dict:
    out = {}
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f, delimiter=";"):
            k = chiave(r.get("dataverseId") or r.get("doi") or "")
            if k:
                out[k] = (r.get("dataverseSize", "").strip(),
                          r.get("fileSytemSize", r.get("fileSystemSize", "")).strip())
    return out


def mappa_lotti() -> dict:
    """DOI -> lotto, dalle liste in lotti/."""
    out = {}
    for f in glob.glob("lotti/dois_lotto_*.txt"):
        n = Path(f).stem.replace("dois_lotto_", "")
        for riga in open(f, encoding="utf-8"):
            if riga.strip() and not riga.startswith("#"):
                out[chiave(riga)] = f"LOTTO_{n}"
    return out


def verifica_doi(doi_dir: Path, sess, con_md5: bool) -> dict:
    doi = doi_da_cartella(doi_dir.name)
    rec = {"lotto": doi_dir.parent.name, "doi": doi}
    problemi = []

    # ── Disco: byte dei dati (objects/vX/objects/**) e dei metadati ──────────
    dati_disco = {}
    byte_meta = 0
    for p in doi_dir.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(doi_dir).as_posix()
        parti = rel.split("/")
        if len(parti) >= 4 and parti[0] == "objects" and parti[2] == "objects":
            dati_disco[rel] = p.stat().st_size
        else:
            byte_meta += p.stat().st_size
    rec["byte_dati_disco"] = sum(dati_disco.values())
    rec["byte_metadati_disco"] = byte_meta

    vers_disco = sorted(d.name for d in (doi_dir / "objects").glob("v*") if d.is_dir())
    rec["versioni_disco"] = " ".join(vers_disco)

    # ── Manifest: contenuti conservati, voci senza contenuto ─────────────────
    contenuti = {}          # percorso -> (id, rappresentazione, checksum)
    senza_contenuto = []    # (versione, id, label)
    for v in vers_disco:
        fj = doi_dir / "objects" / v / "metadata" / "files.json"
        if not fj.is_file():
            problemi.append(f"files.json assente in {v}")
            continue
        for e in json.load(open(fj, encoding="utf-8")).get("file", []):
            perc = e.get("percorso_contenuto")
            if not perc:
                senza_contenuto.append((v, e.get("id"), e.get("label")))
                continue
            chk = (e.get("checksum") or {}).get("valore")
            contenuti.setdefault(perc, (e.get("id"), e.get("rappresentazione"), chk))
    rec["n_contenuti"] = len(contenuti)
    rec["n_voci_senza_contenuto"] = len(senza_contenuto)
    if senza_contenuto:
        problemi.append("senza contenuto: " + "; ".join(
            f"{v} id {i} '{l}'" for v, i, l in senza_contenuto[:5]))

    # ── API: dimensioni attese e versioni pubblicate oggi ────────────────────
    try:
        versioni = get_versioni(doi, sess)
    except RuntimeError as e:
        rec["esito"] = "ERRORE_API"
        rec["dettaglio"] = str(e)
        return rec

    per_id = {}
    for v in versioni:
        for f in v.get("files", []):
            df = f.get("dataFile", {})
            if df.get("id") is not None:
                per_id[df["id"]] = df
    pubblicate = sorted((v for v in versioni
                         if v.get("versionState") not in ("DRAFT", "DEACCESSIONED")),
                        key=lambda v: (v.get("versionNumber") or 0,
                                       v.get("versionMinorNumber") or 0))
    tags_api = [vtag(v) for v in pubblicate]
    rec["versioni_api"] = " ".join(tags_api)
    rec["n_major_api"] = len({v.get("versionNumber") for v in pubblicate})
    rec["bozza"] = "si" if any(v.get("versionState") == "DRAFT" for v in versioni) else ""
    nuove = [t for t in tags_api if t not in vers_disco]
    sparite = [t for t in vers_disco if t not in tags_api]
    rec["versioni_nuove"] = " ".join(nuove)
    rec["versioni_non_piu_pubblicate"] = " ".join(sparite)

    if pubblicate:
        ult = pubblicate[-1]
        rec["byte_ultima_versione"] = sum(
            int(f.get("dataFile", {}).get("filesize") or 0) for f in ult.get("files", []))
        rec["byte_ultima_versione_originali"] = sum(
            int(dimensione_attesa(f.get("dataFile", {}),
                                  "originale" if f.get("dataFile", {}).get("originalFileSize")
                                  else "nativo") or 0)
            for f in ult.get("files", []))

    # ── Confronto file per file ──────────────────────────────────────────────
    attesi = 0
    dim_errata = []
    mancanti_disco = []
    md5_errati = []
    for perc, (fid, rappr, chk) in contenuti.items():
        df = per_id.get(fid)
        att = dimensione_attesa(df, rappr) if df else None
        if att is not None:
            attesi += int(att)
        if perc not in dati_disco:
            mancanti_disco.append(perc)
            continue
        if att is not None and rappr != "derivata_tab" and int(att) != dati_disco[perc]:
            dim_errata.append(f"{perc} ({dati_disco[perc]} B, attesi {att} B)")
        if con_md5 and chk and rappr != "derivata_tab":
            if md5_file(doi_dir / perc).lower() != chk.lower():
                md5_errati.append(perc)
    extra = [p for p in dati_disco if p not in contenuti]

    rec["byte_dati_attesi"] = attesi
    rec["n_dim_errata"] = len(dim_errata)
    rec["n_mancanti_su_disco"] = len(mancanti_disco)
    rec["n_file_non_citati"] = len(extra)
    if con_md5:
        rec["n_md5_errati"] = len(md5_errati)
    if mancanti_disco:
        problemi.append("citati ma assenti: " + "; ".join(mancanti_disco[:5]))
    if dim_errata:
        problemi.append("dimensione errata: " + "; ".join(dim_errata[:5]))
    if extra:
        problemi.append("non citati da files.json: " + "; ".join(extra[:5]))
    if md5_errati:
        problemi.append("MD5 errato: " + "; ".join(md5_errati[:5]))

    # ── Esito ────────────────────────────────────────────────────────────────
    if senza_contenuto or mancanti_disco:
        esito = "FILE_MANCANTI"
    elif dim_errata or md5_errati:
        esito = "FILE_DIVERSI"
    elif extra:
        esito = "FILE_NON_CITATI"
    elif sparite:
        esito = "VERSIONI_NON_PIU_PUBBLICATE"
    elif nuove:
        esito = "NUOVE_VERSIONI_ONLINE"
    else:
        esito = "OK"
    rec["esito"] = esito
    rec["dettaglio"] = " | ".join(problemi)
    return rec


COLONNE = ["lotto", "doi", "esito", "dv_size_csv", "fs_size_csv",
           "byte_dati_disco", "byte_metadati_disco", "byte_dati_attesi",
           "byte_ultima_versione", "byte_ultima_versione_originali",
           "copie_rispetto_ultima", "n_major_api", "versioni_disco", "versioni_api",
           "versioni_nuove", "versioni_non_piu_pubblicate", "bozza",
           "n_contenuti", "n_voci_senza_contenuto", "n_mancanti_su_disco",
           "n_dim_errata", "n_file_non_citati", "n_md5_errati", "dettaglio"]


def main():
    _load_dotenv()
    ap = argparse.ArgumentParser(description="Verifica in sola lettura dei pacchetti scaricati")
    ap.add_argument("--ts", required=True, help="cartella che contiene i LOTTO_NN")
    ap.add_argument("--csv-dv", help="CSV del team Dataverse da affiancare")
    ap.add_argument("--out", default="verifica_scaricati.csv")
    ap.add_argument("--doi", nargs="*", help="limita la verifica a questi DOI")
    ap.add_argument("--md5", action="store_true", help="ricalcola anche gli MD5 (lento)")
    args = ap.parse_args()

    sess = requests.Session()
    key = os.environ.get("DATAVERSE_API_KEY", "")
    if key:
        sess.headers["X-Dataverse-key"] = key
    sess.verify = os.environ.get("DATAVERSE_SSL_VERIFY", "true").lower() not in ("false", "0", "no")

    filtro = {chiave(d) for d in args.doi} if args.doi else None
    dv = leggi_csv_dv(args.csv_dv) if args.csv_dv else {}
    lotti = mappa_lotti()

    cartelle = sorted(Path(p) for p in glob.glob(os.path.join(args.ts, "LOTTO_*", "doi_*")))
    if filtro:
        cartelle = [c for c in cartelle if chiave(doi_da_cartella(c.name)) in filtro]

    risultati, visti = [], set()
    for i, c in enumerate(cartelle, 1):
        rec = verifica_doi(c, sess, args.md5)
        k = chiave(rec["doi"])
        visti.add(k)
        if k in dv:
            rec["dv_size_csv"], rec["fs_size_csv"] = dv[k]
        u = rec.get("byte_ultima_versione_originali") or 0
        if u:
            rec["copie_rispetto_ultima"] = f"{rec.get('byte_dati_disco', 0) / u:.2f}"
        risultati.append(rec)
        print(f"[{i}/{len(cartelle)}] {rec['lotto']} {rec['doi']}: {rec['esito']}", flush=True)
        time.sleep(PAUSA)

    # DOI presenti nel CSV del team Dataverse ma senza cartella su disco
    if not filtro:
        for k, (dvs, fss) in sorted(dv.items()):
            if k not in visti:
                risultati.append({
                    "lotto": lotti.get(k, ""), "doi": f"doi:{k}",
                    "esito": "IN_LISTA_NON_SCARICATO" if k in lotti else "NON_IN_LISTA_21_10",
                    "dv_size_csv": dvs, "fs_size_csv": fss})

    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLONNE, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(risultati)

    conteggi = {}
    for r in risultati:
        conteggi[r["esito"]] = conteggi.get(r["esito"], 0) + 1
    print("\n== Riepilogo")
    for e, n in sorted(conteggi.items(), key=lambda x: -x[1]):
        print(f"  {e:32s} {n}")
    print(f"  Dettaglio in: {args.out}")


if __name__ == "__main__":
    main()
