#!/usr/bin/env python3
# =============================================================================
# verifica_raggiungibilita.py  —  strumento di sola lettura (Fase 0 migrazione)
#
# Progetto Arkive — Università degli Studi di Milano, Direzione ICT
#
# SCOPO
#   Prima di azzerare gli AIP sperimentali e ri-acquisire tutto con la pipeline
#   corretta (download degli originali), verifica per ogni DOI dello scope che:
#     - il dataset risponda ancora su Dataverse (non rimosso/deaccessionato)
#     - sia pubblicato/accessibile (segnala bozze, accesso negato, file ristretti)
#     - quanti file contiene e QUALE VOLUME avra' la ri-acquisizione con gli
#       ORIGINALI (usa originalFileSize per gli ingeriti, fileSize altrimenti).
#       Il conteggio segue la regola di scarica_dataverse.py: i file vengono
#       scaricati solo alla PRIMA VERSIONE PUBBLICATA DI OGNI MAJOR (le minor
#       successive sono solo metadati) e le bozze (DRAFT) sono escluse. Per
#       confronto il report riporta anche il totale su tutte le versioni.
#
#   Non cancella e non scrive nulla su Dataverse: esegue solo GET. L'unico file
#   scritto in locale e' il report JSON (e i DOI non raggiungibili in un .txt).
#   La decisione sui DOI non raggiungibili resta MANUALE (potrebbero essere
#   l'unico esemplare rimasto nel vecchio AIP).
#
# USO
#   cd tools/dataverse-archivematica
#   # I parametri vengono letti dal file .env della cartella corrente (stesso
#   # .env della pipeline: DATAVERSE_URL, DATAVERSE_API_KEY, DATAVERSE_SSL_VERIFY). Le
#   # variabili esportate nella shell hanno comunque la precedenza sul .env.
#   python3 verifica_raggiungibilita.py [lista_doi.txt] [--sleep 0.1]
#
#   Default lista: dois_scope.txt
#   Report:        reacquisizione_report.json   (resumibile: skip dei DOI gia' fatti)
#   Non raggiung.: doi_non_raggiungibili.txt
#
# Dipendenza: requests (gia' usata dalla pipeline).
# =============================================================================

import argparse
import json
import os
import sys
import time

import requests
import urllib3


def _load_dotenv(env_file: str = ".env") -> None:
    """
    Carica variabili da un file .env senza dipendenze esterne (stesso
    comportamento di scarica_dataverse.py). Formato: KEY=value, ignora righe
    vuote e commenti (#). Le variabili gia' presenti nell'ambiente NON vengono
    sovrascritte (la shell ha la precedenza sul .env).
    """
    if not os.path.isfile(env_file):
        return
    with open(env_file, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key   = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


# IMPORTANTE: caricare il .env PRIMA di leggere le costanti che ne dipendono.
_load_dotenv()

BASE_URL   = os.environ.get("DATAVERSE_URL", "https://dataverse.unimi.it").rstrip("/")
API_KEY    = os.environ.get("DATAVERSE_API_KEY", "")
# Verifica SSL verso Dataverse: DATAVERSE_SSL_VERIFY, non SSL_VERIFY (che nel
# .env condiviso vale false per i certificati self-signed di Archivematica).
SSL_VERIFY = os.environ.get("DATAVERSE_SSL_VERIFY", "true").lower() not in ("false", "0", "no")

REPORT_PATH   = "reacquisizione_report.json"
# Criterio con cui sono calcolati n_file e size_acquisizione. Lo legge
# prepara_lotti.py per riconoscere i report prodotti col criterio precedente
# (somma su tutte le versioni), che sovrastimano file e volume.
CRITERIO_VOLUME = "prima_versione_di_ogni_major"
UNREACH_PATH  = "doi_non_raggiungibili.txt"
RETRIES       = 4
BACKOFF_BASE  = 3      # secondi: attesa = BACKOFF_BASE * tentativo


def _headers() -> dict:
    return {"X-Dataverse-key": API_KEY} if API_KEY else {}


def _e_404_autentico(r):
    """
    Distingue un 404 EMESSO DA DATAVERSE (dataset realmente inesistente) da un
    404 spurio prodotto da proxy/WAF/rate-limiting.

    Restituisce (autentico: bool, messaggio: str|None).

    Il discriminante affidabile e' la presenza di un CORPO JSON di Dataverse
    (`{"status": "ERROR", "message": ...}`): un blocco intermedio restituisce
    HTML, corpo vuoto o non-JSON, mai il JSON dell'applicazione.

    NB: NON si puo' filtrare sul testo del messaggio. Verificato su
    dataverse.unimi.it: per un DOI inesistente questa installazione risponde
        {"status":"ERROR","message":"When accessing a dataset based on
         Persistent ID, a persistentId query parameter must be present."}
    cioe' un messaggio fuorviante che non contiene "not found" (difetto noto
    di alcune versioni Dataverse nella gestione dell'eccezione). Filtrare su
    "not found" faceva sfuggire le rimozioni reali.

    Nel dubbio si considera NON autentico -> si ritenta -> DA_RIVERIFICARE.
    """
    ctype = (r.headers.get("Content-Type") or "").lower()
    if "json" not in ctype:
        return False, None
    try:
        body = r.json()
    except ValueError:
        return False, None
    if not isinstance(body, dict) or body.get("status") != "ERROR":
        return False, None
    return True, body.get("message")


def _get_dataset(doi: str):
    """
    GET del dataset via native API.

    Restituisce (esito, payload) dove esito e':
      200          -> payload = json del dataset
      404          -> 404 CONFERMATO su tutti i tentativi (dataset inesistente)
      401 / 403    -> accesso negato (definitivo)
      "TRANSITORIO"-> 429, 5xx, errore di rete o 404 non confermato
                      (NON e' una prova di rimozione: va riverificato)

    NB sul 404: un 404 da rate limiting e' INDISTINGUIBILE per contenuto da un
    404 reale. Verificato su dataverse.unimi.it: sotto throttling il server
    risponde 404 con lo stesso corpo JSON ("...a persistentId query parameter
    must be present") anche per dataset esistenti. L'unico discriminante
    affidabile e' la RIPETIZIONE con pausa: un dataset davvero inesistente
    risponde 404 a ogni tentativo, il throttling cede. Il 404 e' quindi
    definitivo solo se confermato su TUTTI i tentativi.
    """
    if not SSL_VERIFY:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    url = f"{BASE_URL}/api/datasets/:persistentId/versions"
    dettaglio = None
    n_404 = 0
    messaggio_404 = None
    for tentativo in range(1, RETRIES + 1):
        try:
            r = requests.get(url, params={"persistentId": doi}, headers=_headers(),
                             timeout=60, verify=SSL_VERIFY)

            if r.status_code == 200:
                try:
                    return 200, r.json()
                except ValueError:
                    dettaglio = "200 con corpo non-JSON (probabile pagina proxy)"

            elif r.status_code == 404:
                # Non decidibile al primo colpo: si conta e si ritenta.
                n_404 += 1
                _, messaggio = _e_404_autentico(r)
                messaggio_404 = messaggio or messaggio_404
                dettaglio = "404 (da confermare con i tentativi successivi)"

            elif r.status_code in (401, 403):
                return r.status_code, None    # definitivo

            elif r.status_code == 429 or r.status_code >= 500:
                dettaglio = f"HTTP {r.status_code} (throttling o errore server)"

            else:
                dettaglio = f"HTTP {r.status_code}"

        except requests.exceptions.RequestException as e:
            dettaglio = f"errore di rete: {e}"

        # Caso transitorio: attesa progressiva e nuovo tentativo
        if tentativo < RETRIES:
            time.sleep(BACKOFF_BASE * tentativo)

    # 404 su TUTTI i tentativi: si considera un dataset realmente inesistente.
    if n_404 == RETRIES:
        return 404, messaggio_404
    return "TRANSITORIO", dettaglio


def _size_acquisizione(df: dict) -> int:
    """Dimensione che avra' il file ri-acquisito: originale se ingerito."""
    if df.get("originalFileName") or df.get("originalFileFormat"):
        return int(df.get("originalFileSize") or df.get("fileSize")
                   or df.get("filesize") or 0)
    return int(df.get("fileSize") or df.get("filesize") or 0)


def _size_tab(df: dict) -> int:
    return int(df.get("fileSize") or df.get("filesize") or 0)


def analizza(doi: str) -> dict:
    status, payload = _get_dataset(doi)

    if status == 200:
        # L'endpoint /versions restituisce la LISTA di tutte le versioni
        # (con la API key anche l'eventuale bozza). Stessa regola di
        # scarica_dataverse.py: bozze escluse, file scaricati solo alla prima
        # versione pubblicata di ogni major (objects/vX.Y/objects/); le minor
        # successive hanno solo metadati. Il totale su tutte le versioni
        # resta nel report (n_file_tutte_versioni, size_tutte_versioni) come
        # confronto con il criterio precedente.
        versioni = payload.get("data", [])
        if not isinstance(versioni, list):
            versioni = []
        # Bozze e versioni ritirate (DEACCESSIONED) escluse, come in
        # scarica_dataverse.py (versioni ritirate: decisione del 27/10/2026).
        esclusi  = ("DRAFT", "DEACCESSIONED")
        bozze    = [v for v in versioni if v.get("versionState") == "DRAFT"]
        ritirate = [v for v in versioni if v.get("versionState") == "DEACCESSIONED"]
        numerate = sorted((v for v in versioni if v.get("versionState") not in esclusi),
                          key=lambda v: (v.get("versionNumber") or 0,
                                         v.get("versionMinorNumber") or 0))
        prime_major = {}
        for v in numerate:
            prime_major.setdefault(v.get("versionNumber") or 0, v)

        n_file_tot = n_ing = n_restr = 0
        size_orig = size_tab = 0
        for ver in prime_major.values():
            for f in ver.get("files", []):
                df = f.get("dataFile", {})
                n_file_tot += 1
                if df.get("originalFileName") or df.get("originalFileFormat"):
                    n_ing += 1
                if f.get("restricted"):
                    n_restr += 1
                size_orig += _size_acquisizione(df)
                size_tab  += _size_tab(df)

        n_file_tutte = sum(len(v.get("files", [])) for v in numerate)
        size_tutte   = sum(_size_acquisizione(f.get("dataFile", {}))
                           for v in numerate for f in v.get("files", []))

        # Vuoto = nessun file in nessuna versione pubblicata (stesso criterio
        # di _dataset_has_files() in scarica_dataverse.py, bozze escluse).
        stato = "OK" if n_file_tot else "VUOTO"

        # Dati dell'ultima versione, utili come riferimento rapido.
        ultima      = versioni[0] if versioni else {}
        n_file_ult  = len(ultima.get("files", []))

        return {
            "doi": doi, "stato": stato,
            "versionState": ultima.get("versionState"),
            "criterio_volume": CRITERIO_VOLUME,
            "n_versioni": len(numerate),   # versioni pubblicate (bozze e ritirate escluse)
            "n_major": len(prime_major),   # versioni con download dei file
            "n_bozze": len(bozze),
            "n_deaccessioned": len(ritirate),
            "n_file_ultima": n_file_ult,
            "n_file": n_file_tot,          # file da scaricare (prime delle major)
            "n_ingeriti": n_ing, "n_ristretti": n_restr,
            "size_acquisizione": size_orig, "size_tab": size_tab,
            "n_file_tutte_versioni": n_file_tutte,
            "size_tutte_versioni":   size_tutte,
        }

    if status == 404:
        # 404 autentico di Dataverse: il dataset non esiste piu'.
        return {"doi": doi, "stato": "NON_RAGGIUNGIBILE", "http": 404,
                "messaggio_server": payload}
    if status in (401, 403):
        return {"doi": doi, "stato": "ACCESSO_NEGATO", "http": status}
    # Esito transitorio (404 spurio, throttling, rete): NON e' una prova di
    # rimozione. Va riverificato e non entra mai in doi_non_raggiungibili.txt.
    return {"doi": doi, "stato": "DA_RIVERIFICARE", "dettaglio": str(payload)}


def _fmt_gb(n_byte: int) -> str:
    return f"{n_byte / (1024**3):.2f} GB"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("lista", nargs="?", default="dois_scope.txt")
    ap.add_argument("--sleep", type=float, default=0.3,
                    help="pausa in secondi tra un DOI e l'altro (default 0.3, "
                         "riduce il rischio di rate-limiting su liste lunghe)")
    ap.add_argument("--force", action="store_true",
                    help="ri-controlla anche i DOI gia' conclusi nel report")
    args = ap.parse_args()

    if not os.path.isfile(args.lista):
        print(f"ERRORE: lista non trovata: {args.lista}", file=sys.stderr)
        return 1

    dois = []
    with open(args.lista, encoding="utf-8") as fh:
        for riga in fh:
            riga = riga.strip()
            if not riga or riga.startswith("#"):
                continue
            dois.append(riga if riga.startswith("doi:") else f"doi:{riga}")
    # dedup preservando l'ordine
    visti = set()
    dois = [d for d in dois if not (d in visti or visti.add(d))]

    # Resume: carica risultati precedenti. Gli stati NON definitivi
    # (DA_RIVERIFICARE) vengono comunque ritentati al run successivo.
    STATI_DEFINITIVI = ("OK", "VUOTO", "NON_RAGGIUNGIBILE", "ACCESSO_NEGATO")
    risultati: dict = {}
    if os.path.isfile(REPORT_PATH) and not args.force:
        try:
            for r in json.load(open(REPORT_PATH, encoding="utf-8")).get("dettaglio", []):
                risultati[r["doi"]] = r
        except Exception:
            risultati = {}

    def _concluso(r: dict) -> bool:
        # OK/VUOTO calcolati col criterio precedente (senza criterio_volume)
        # vanno ricalcolati: altrimenti il report mescolerebbe due criteri.
        if r.get("stato") in ("OK", "VUOTO"):
            return r.get("criterio_volume") == CRITERIO_VOLUME
        return r.get("stato") in STATI_DEFINITIVI

    da_ritentare = sum(1 for r in risultati.values() if not _concluso(r))

    print(f"Istanza    : {BASE_URL}")
    print(f"API key    : {'presente' if API_KEY else 'assente'}")
    print(f"DOI totali : {len(dois)}   (gia' conclusi: "
          f"{len(risultati) - da_ritentare}, da ritentare: {da_ritentare})")
    print("-" * 60)

    for i, doi in enumerate(dois, 1):
        pregresso = risultati.get(doi)
        if pregresso and not args.force and _concluso(pregresso):
            continue
        res = analizza(doi)
        risultati[doi] = res
        nota = res.get("stato")
        if res.get("stato") in ("OK", "VUOTO"):
            nota += (f"  ver={res.get('n_versioni', '?')}"
                     f" major={res.get('n_major', '?')}"
                     f" file={res['n_file']} ingeriti={res['n_ingeriti']}")
            if res.get("n_bozze"):
                nota += " BOZZA"
            if res.get("n_deaccessioned"):
                nota += f" RITIRATE={res['n_deaccessioned']}"
            if res.get("n_ristretti"):
                nota += f" RISTRETTI={res['n_ristretti']}"
            nota += f"  ~{_fmt_gb(res['size_acquisizione'])}"
        print(f"[{i}/{len(dois)}] {doi.split('/')[-1]:10s} -> {nota}")

        # salvataggio incrementale (resumibilita')
        if i % 20 == 0:
            _salva(risultati)
        if args.sleep:
            time.sleep(args.sleep)

    _salva(risultati)
    _riepilogo(risultati)
    return 0


def _salva(risultati: dict) -> None:
    ordinati = list(risultati.values())
    with open(REPORT_PATH, "w", encoding="utf-8") as fh:
        json.dump({"dettaglio": ordinati}, fh, indent=2, ensure_ascii=False)
    non_ragg = [r["doi"] for r in ordinati
                if r["stato"] in ("NON_RAGGIUNGIBILE", "ACCESSO_NEGATO")]
    if non_ragg:
        with open(UNREACH_PATH, "w", encoding="utf-8") as fh:
            fh.write("\n".join(non_ragg) + "\n")


def _riepilogo(risultati: dict) -> None:
    vals = list(risultati.values())
    def conta(s): return sum(1 for r in vals if r["stato"] == s)
    ok       = conta("OK")
    vuoti    = conta("VUOTO")
    nonragg  = conta("NON_RAGGIUNGIBILE")
    negato   = conta("ACCESSO_NEGATO")
    riverif  = conta("DA_RIVERIFICARE")
    tot_size = sum(r.get("size_acquisizione", 0) for r in vals)
    tot_tab  = sum(r.get("size_tab", 0) for r in vals)
    ristretti = sum(1 for r in vals if r.get("n_ristretti"))

    print("\n" + "=" * 60)
    print("RIEPILOGO")
    print(f"  DOI totali analizzati        : {len(vals)}")
    print(f"  OK (con file)                : {ok}")
    print(f"  VUOTI (bozza/embargo/nofile) : {vuoti}")
    print(f"  NON RAGGIUNGIBILI (404 reale): {nonragg}   -> vedi {UNREACH_PATH}")
    print(f"  ACCESSO NEGATO               : {negato}")
    print(f"  DA RIVERIFICARE (transitori) : {riverif}")
    print(f"  DOI con file RISTRETTI       : {ristretti}")
    tot_tutte = sum(r.get("size_tutte_versioni", 0) for r in vals)
    print(f"  DOI con bozza (esclusa)      : {sum(1 for r in vals if r.get('n_bozze'))}")
    print(f"  Versioni pubblicate          : {sum(r.get('n_versioni', 0) for r in vals)}")
    print(f"    di cui con download (major): {sum(r.get('n_major', 0) for r in vals)}")
    print(f"  File da scaricare            : {sum(r.get('n_file', 0) for r in vals)}"
          f"  (tutte le versioni: {sum(r.get('n_file_tutte_versioni', 0) for r in vals)})")
    print(f"  Volume ri-acquisizione (orig): {_fmt_gb(tot_size)}"
          f"  (tutte le versioni: {_fmt_gb(tot_tutte)})")
    print(f"  Volume equivalente in .tab   : {_fmt_gb(tot_tab)}")

    if riverif:
        print(f"\n  {riverif} DOI hanno dato esiti TRANSITORI (404 senza corpo")
        print("  Dataverse, throttling, rete). NON sono prove di rimozione e non")
        print("  entrano in " + UNREACH_PATH + ". Rilancia lo strumento per")
        print("  ritentarli (il resume li riprende in automatico); se restano")
        print("  molti, aumenta la pausa: --sleep 1")
    if nonragg or negato:
        print("\n  ATTENZIONE: i DOI non raggiungibili / accesso negato vanno")
        print("  valutati a MANO prima di azzerare i rispettivi AIP: potrebbero")
        print("  essere l'unico esemplare rimasto.")
    if riverif == 0 and (nonragg or negato):
        print("\n  Nessun esito transitorio pendente: il quadro e' stabile.")


if __name__ == "__main__":
    sys.exit(main())
