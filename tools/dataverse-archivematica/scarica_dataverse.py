#!/usr/bin/env python3
"""
scarica_dataverse.py
--------------------
Scarica tutte le versioni PUBBLICATE di ogni dataset (+ metadati JSON) da
dataverse.unimi.it sulla base dei DOI contenuti in dois.txt.

I file vengono scaricati UNA volta per major release: solo la prima versione
pubblicata di ogni major (di norma x.0). Nelle minor release di Dataverse
cambiano solo i metadati (verificato con analizza_versioni.py sui 717 DOI
della lista del 30/09/2026: 0 file aggiunti, rimossi o cambiati in 523
passaggi minor), quindi per le minor si conservano solo i metadati e un
manifest files.json che rimanda ai contenuti gia' presenti nel pacchetto.
Salvaguardia: un file di una minor assente dalla versione di riferimento
(id nuovo o checksum diverso) viene comunque scaricato e segnalato a log come
[ANOMALIA]. Le bozze (DRAFT) non vengono scaricate.

Struttura output (compatibile con Archivematica):

  DATASET_TRASFERITI/
    <doi_sanitizzato>/
      objects/
        v1.0/                <- prima versione della major 1: modalita' download
          objects/           <- file del dataset
            file1.csv
          metadata/          <- metadati Dataverse della versione
            dataverse.json
            metadata.csv     <- DC per questa versione (preservation)
            files.json       <- manifest dei file della versione
            dcat.json        <- DCAT-AP JSON-LD (solo se EXPORT_DCAT=true)
            schema.json      <- Schema.org JSON-LD (solo se EXPORT_DCAT=true)
        v1.1/                <- minor: modalita' solo_metadati (niente objects/)
          metadata/
            dataverse.json
            metadata.csv
            files.json       <- id, label corrente, checksum e percorso del
                                contenuto (es. objects/v1.0/objects/file1.csv)
            dcat.json        <- (solo se EXPORT_DCAT=true)
            schema.json      <- (solo se EXPORT_DCAT=true)
        v2.0/                <- nuova major: modalita' download
          objects/
          metadata/
      metadata/
        metadata.csv         <- DC per i file presenti nel pacchetto (letto da
                                Archivematica)
  riepilogo_download.json    <- per versione: modalita, file, anomalie
  doi_vuoti.json             <- DOI senza file (non viene creata la directory)

Nota DCAT: il file dcat.json viene generato localmente a partire dai metadati
gia' scaricati (dataverse.json), senza chiamate HTTP aggiuntive. Ogni versione
produce il proprio dcat.json con i metadati della versione specifica.

La API key puo' essere fornita in tre modi (ordine di priorita'):
  1. Argomento da riga di comando: --apikey <chiave>
  2. Variabile d'ambiente:         DATAVERSE_API_KEY=<chiave>
  3. Costante API_KEY nel codice (sconsigliato per sicurezza)

Uso:
  python scarica_dataverse.py
  python scarica_dataverse.py --apikey <chiave>
  python scarica_dataverse.py --dois mia_lista.txt --output CARTELLA_OUT
  python scarica_dataverse.py --dcat        # abilita DCAT-AP e Schema.org
  EXPORT_DCAT=true python scarica_dataverse.py
"""

import argparse
import csv
import hashlib
import logging
import json
import os
import re
import sys
import time
import urllib3
from datetime import datetime, timezone
from pathlib import Path

import requests


def _load_dotenv(env_file: str = ".env") -> None:
    """
    Carica variabili da un file .env senza dipendenze esterne.
    Formato supportato: KEY=value, ignora righe vuote e commenti (#).
    Le variabili gia' presenti nell'ambiente non vengono sovrascritte.
    """
    p = Path(env_file)
    if not p.exists():
        return
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key   = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv()

# ── Logging ───────────────────────────────────────────────────────────────────

LOG_DIR = os.environ.get("LOG_DIR", "logs")


def setup_logging(script_name: str = "scarica_dataverse") -> logging.Logger:
    """
    Configura il logging su file e su console contemporaneamente.
    Il file di log viene creato in LOG_DIR con nome:
      <script_name>_<YYYYMMDD>_<HHMMSS>.log
    LOG_DIR e' configurabile nel .env (default: logs/).
    """
    log_dir = Path(LOG_DIR)
    log_dir.mkdir(parents=True, exist_ok=True)

    timestamp  = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file   = log_dir / f"{script_name}_{timestamp}.log"

    logger = logging.getLogger(script_name)
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    # Handler file (tutti i livelli, con timestamp)
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s  %(message)s",
                                       datefmt="%Y-%m-%d %H:%M:%S"))

    # Handler console (stesso output di print, senza timestamp)
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.DEBUG)
    ch.setFormatter(logging.Formatter("%(message)s"))

    logger.addHandler(fh)
    logger.addHandler(ch)

    # Reindirizza print() al logger in modo trasparente
    import builtins
    _original_print = builtins.print
    def _logging_print(*args, **kwargs):
        sep  = kwargs.get("sep", " ")
        text = sep.join(str(a) for a in args)
        # end/flush ignorati: il logger gestisce tutto
        logger.info(text)
    builtins.print = _logging_print

    logger.info(f"Log salvato in: {log_file}")
    return logger


# ── Configurazione ────────────────────────────────────────────────────────────

BASE_URL           = "https://dataverse.unimi.it"
DOIS_FILE          = "dois.txt"
OUTPUT_DIR         = os.environ.get("OUTPUT_DIR", "DATASET_TRASFERITI")
RETRY_ATTEMPTS     = 3
RETRY_DELAY        = 5    # secondi tra tentativi
REQUEST_TIMEOUT    = 60   # secondi per ogni richiesta HTTP
PAUSE_BETWEEN_DOIS = 2    # secondi di cortesia tra DOI diversi

# API key Dataverse — lasciare "" per usare --apikey o la variabile d'ambiente
API_KEY = ""

# Verifica del certificato SSL di dataverse.unimi.it.
# Variabile DISTINTA da SSL_VERIFY: quest'ultima nel .env condiviso vale
# "false" per i certificati self-signed di Archivematica e, se letta qui,
# disattivava anche la verifica verso Dataverse, che ha un certificato valido.
# Questo script parla solo con Dataverse: SSL_VERIFY viene ignorata.
DATAVERSE_SSL_VERIFY: bool = os.environ.get(
    "DATAVERSE_SSL_VERIFY", "true").lower() not in ("false", "0", "no")

# Esportazione DCAT-AP e Schema.org (sovrascrivibile con EXPORT_DCAT=true nel .env)
EXPORT_DCAT: bool = os.environ.get("EXPORT_DCAT", "false").lower() in ("true", "1", "yes")

# ── Utility ───────────────────────────────────────────────────────────────────

def sanitize(text: str) -> str:
    """Rende una stringa sicura come nome di cartella/file."""
    return re.sub(r'[\\/:*?"<>|]', '_', text).strip()


def version_tag(major: int, minor: int) -> str:
    """Restituisce una stringa tipo v2.1 usata come nome cartella versione."""
    return f"v{major}.{minor}"


def load_dois(path: str) -> list[str]:
    """Legge la lista DOI dal file, ignorando righe vuote e commenti (#)."""
    p = Path(path)
    if not p.exists():
        print(f"[ERRORE] File DOI non trovato: {path}", file=sys.stderr)
        sys.exit(1)
    dois = [l.strip() for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.strip().startswith("#")]
    if not dois:
        print(f"[ATTENZIONE] Nessun DOI trovato in {path}.", file=sys.stderr)
        sys.exit(0)
    return dois


# ── HTTP helper ───────────────────────────────────────────────────────────────

# Chiave attiva — impostata da main() dopo aver risolto la priorita'
_active_api_key: str = ""

# Verifica SSL attiva — impostata da main()
_ssl_verify: bool = True


def resolve_api_key(cli_value: str) -> str:
    """
    Risolve la API key secondo l'ordine di priorita':
      1. --apikey da riga di comando
      2. Variabile d'ambiente DATAVERSE_API_KEY
      3. Costante API_KEY nel codice
    """
    if cli_value:
        return cli_value
    env = os.environ.get("DATAVERSE_API_KEY", "")
    if env:
        return env
    return API_KEY


def _build_headers() -> dict:
    """Restituisce gli header HTTP con la API key, se presente."""
    headers = {}
    if _active_api_key:
        headers["X-Dataverse-key"] = _active_api_key
    return headers


def get_with_retry(url: str, params: dict = None, stream: bool = False):
    """
    GET con retry automatico sugli errori transitori.

    NON ritenta sugli errori client definitivi (4xx tranne 408 e 429): un 400 o
    un 404 sono risposte stabili del server, ritentarli spreca solo tempo e
    carico. Fa eccezione il 429 (rate limiting), che e' per sua natura
    transitorio, e il 408 (request timeout).

    NB: il test sulla presenza della risposta DEVE essere `is not None`.
    requests.Response implementa __bool__ restituendo self.ok, quindi una
    risposta 4xx/5xx e' falsy: con `if e.response` lo status non veniva mai
    letto (compariva "HTTP ?" nei log) e la scorciatoia sui 404 non scattava mai.
    """
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            if not _ssl_verify:
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            r = requests.get(
                url,
                params=params,
                headers=_build_headers(),
                timeout=REQUEST_TIMEOUT,
                stream=stream,
                verify=_ssl_verify,
            )
            r.raise_for_status()
            return r
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            # Errori client definitivi: inutile ritentare, si rilancia subito.
            if status is not None and 400 <= status < 500 and status not in (408, 429):
                raise
            print(f"  [Tentativo {attempt}/{RETRY_ATTEMPTS}] "
                  f"HTTP {status if status is not None else '?'}: {e}")
        except requests.exceptions.RequestException as e:
            print(f"  [Tentativo {attempt}/{RETRY_ATTEMPTS}] Errore di rete: {e}")
        if attempt < RETRY_ATTEMPTS:
            time.sleep(RETRY_DELAY)
    raise RuntimeError(
        f"Impossibile raggiungere {url} dopo {RETRY_ATTEMPTS} tentativi.")


# ── API Dataverse ─────────────────────────────────────────────────────────────

def get_all_versions(doi: str) -> list[dict]:
    """
    Restituisce tutte le versioni pubblicate di un dataset.
    Endpoint: GET /api/datasets/:persistentId/versions?persistentId=<doi>
    """
    url    = f"{BASE_URL}/api/datasets/:persistentId/versions"
    params = {"persistentId": doi}
    r      = get_with_retry(url, params=params)
    return r.json().get("data", [])


def get_version_export(doi: str, version_str: str,
                       exporter: str = "dataverse_json") -> dict | None:
    """
    Esporta i metadati di una specifica versione.
    Endpoint: GET /api/datasets/export?exporter=...&persistentId=<doi>&version=<major.minor>
    """
    url    = f"{BASE_URL}/api/datasets/export"
    params = {"exporter": exporter, "persistentId": doi, "version": version_str}
    try:
        r = get_with_retry(url, params=params)
        return r.json()
    except Exception as e:
        print(f"  [ATTENZIONE] Export {exporter} non riuscito: {e}")
        return None


# ── Generazione DCAT-AP ───────────────────────────────────────────────────────

def _citation_fields(version: dict) -> dict:
    blocks   = version.get("metadataBlocks", {})
    citation = blocks.get("citation", {}).get("fields", [])
    return {f["typeName"]: f for f in citation}


def _compound_values(field: dict, subfield: str) -> list[str]:
    values = field.get("value", [])
    if not isinstance(values, list):
        return []
    results = []
    for item in values:
        if isinstance(item, dict) and subfield in item:
            v = item[subfield].get("value", "")
            if v:
                results.append(str(v).strip())
    return results


def _simple_value(fields: dict, type_name: str) -> str:
    f = fields.get(type_name)
    if not f:
        return ""
    val = f.get("value", "")
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list) and val:
        first = val[0]
        return str(first).strip() if isinstance(first, str) else ""
    return ""


def _compound_concat(fields: dict, type_name: str, subfield: str,
                     sep: str = " | ") -> str:
    f = fields.get(type_name)
    if not f:
        return ""
    return sep.join(_compound_values(f, subfield))


def build_dcat_from_version(doi: str, version: dict) -> str:
    """
    Genera un JSON-LD DCAT-AP 2.x dai metadati di una versione Dataverse.
    Non effettua chiamate HTTP: usa esclusivamente i dati gia' in memoria.
    """
    cf      = _citation_fields(version)
    major   = version.get("versionNumber", 0)
    minor   = version.get("versionMinorNumber", 0)
    vtag    = f"{major}.{minor}"
    doi_uri = f"https://doi.org/{doi.replace('doi:', '')}" if doi else ""

    title       = _simple_value(cf, "title")
    description = _compound_concat(cf, "dsDescription", "dsDescriptionValue", " ")
    issued      = (_simple_value(cf, "productionDate")
                   or _simple_value(cf, "distributionDate")
                   or version.get("releaseTime", "")[:10])
    modified    = version.get("releaseTime", "")[:10]
    license_val = _simple_value(cf, "license") or _simple_value(cf, "termsOfUse")
    language    = _simple_value(cf, "language")
    publisher   = _simple_value(cf, "publisher")

    creators = []
    if "author" in cf:
        names  = _compound_values(cf["author"], "authorName")
        affils = _compound_values(cf["author"], "authorAffiliation")
        for i, name in enumerate(names):
            agent: dict = {"@type": "foaf:Person", "foaf:name": name}
            if i < len(affils) and affils[i]:
                agent["org:memberOf"] = {"@type": "foaf:Organization",
                                         "foaf:name": affils[i]}
            creators.append(agent)

    contact_point = None
    if "datasetContact" in cf:
        contact_names  = _compound_values(cf["datasetContact"], "datasetContactName")
        contact_emails = _compound_values(cf["datasetContact"], "datasetContactEmail")
        if contact_names or contact_emails:
            vcard: dict = {"@type": ["vcard:Individual", "vcard:Kind"]}
            if contact_names:
                vcard["vcard:fn"] = contact_names[0]
            if contact_emails:
                vcard["vcard:hasEmail"] = f"mailto:{contact_emails[0]}"
            contact_point = vcard

    themes   = []
    keywords = []
    if "subject" in cf:
        val    = cf["subject"].get("value", [])
        themes = val if isinstance(val, list) else ([val] if val else [])
    if "keyword" in cf:
        keywords = _compound_values(cf["keyword"], "keywordValue")

    # Mappa algoritmo hashlib -> URI SPDX (evita l'hardcode di md5).
    _SPDX_ALGO = {
        "md5":    "spdx:checksumAlgorithm_md5",
        "sha1":   "spdx:checksumAlgorithm_sha1",
        "sha256": "spdx:checksumAlgorithm_sha256",
        "sha512": "spdx:checksumAlgorithm_sha512",
    }

    distributions = []
    for file_info in version.get("files", []):
        df      = file_info.get("dataFile", {})
        file_id = df.get("id")
        label   = file_info.get("label") or df.get("filename") or f"file_{file_id}"

        # Coerenza con cio' che viene effettivamente conservato: per i file
        # ingeriti come tabellari la pipeline archivia l'ORIGINALE, quindi la
        # distribution descrive l'originale (nome, formato, dimensione, URL con
        # format=original). Il checksum del manifest e' gia' quello dell'originale.
        ingested = _is_ingested_tabular(df)
        # Titolo con il percorso completo: con directoryLabel i soli label
        # possono ripetersi (un dataset reale ha 2150 file e 41 label univoci),
        # producendo distribution indistinguibili fra loro.
        if ingested:
            d_title  = _dest_relativa(file_info,
                                      df.get("originalFileName") or label).as_posix()
            mime     = df.get("originalFileFormat") or df.get("contentType", "")
            size     = df.get("originalFileSize") or df.get("fileSize") or df.get("filesize")
            accessid = f"{BASE_URL}/api/access/datafile/{file_id}?format=original"
        else:
            d_title  = _dest_relativa(file_info, label).as_posix()
            mime     = df.get("contentType", "")
            size     = df.get("fileSize") or df.get("filesize")
            accessid = f"{BASE_URL}/api/access/datafile/{file_id}"

        chk_val, chk_algo = _expected_checksum(df)

        dist: dict = {"@type": "dcat:Distribution", "dct:title": d_title}
        if file_id:
            dist["dcat:accessURL"] = {"@id": accessid}
        if mime:
            dist["dcat:mediaType"] = mime
        if size:
            dist["dcat:byteSize"] = size
        if chk_val:
            dist["spdx:checksum"] = {
                "@type":              "spdx:Checksum",
                "spdx:algorithm":     _SPDX_ALGO.get(chk_algo, "spdx:checksumAlgorithm_md5"),
                "spdx:checksumValue": chk_val,
            }
        if license_val:
            dist["dct:license"] = license_val
        distributions.append(dist)

    dataset: dict = {
        "@context": {
            "dcat":  "http://www.w3.org/ns/dcat#",
            "dct":   "http://purl.org/dc/terms/",
            "foaf":  "http://xmlns.com/foaf/0.1/",
            "org":   "http://www.w3.org/ns/org#",
            "vcard": "http://www.w3.org/2006/vcard/ns#",
            "spdx":  "http://spdx.org/rdf/terms#",
            "xsd":   "http://www.w3.org/2001/XMLSchema#",
            "owl":   "http://www.w3.org/2002/07/owl#",
        },
        "@type":           "dcat:Dataset",
        "@id":             doi_uri,
        "dct:identifier":  doi,
        "owl:versionInfo": vtag,
    }

    if title:       dataset["dct:title"]       = title
    if description: dataset["dct:description"] = description
    if issued:      dataset["dct:issued"]      = {"@type": "xsd:date", "@value": issued}
    if modified and modified != issued:
        dataset["dct:modified"] = {"@type": "xsd:date", "@value": modified}
    if creators:
        dataset["dct:creator"] = creators if len(creators) > 1 else creators[0]
    if publisher:
        dataset["dct:publisher"] = {"@type": "foaf:Organization", "foaf:name": publisher}
    if contact_point:
        dataset["dcat:contactPoint"] = contact_point
    if themes:    dataset["dcat:theme"]        = themes
    if keywords:  dataset["dcat:keyword"]      = keywords
    if license_val: dataset["dct:license"]     = license_val
    if language:  dataset["dct:language"]      = language
    if distributions:
        dataset["dcat:distribution"] = distributions

    return json.dumps(dataset, ensure_ascii=False, indent=2)


# ── Download file ─────────────────────────────────────────────────────────────

def _hash_file(path: Path, algo: str = "md5", chunk: int = 1 << 20) -> str:
    """Calcola l'hash di un file leggendolo a blocchi (algo: 'md5', 'sha1', ...)."""
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _expected_checksum(df: dict) -> tuple[str | None, str]:
    """
    Estrae (valore, algoritmo) del checksum dal dataFile Dataverse, gestendo sia
    df["checksum"] = {"type", "value"} (formato nuovo) sia df["md5"] (vecchio).
    Restituisce (None, "md5") se non disponibile.
    """
    chk = df.get("checksum")
    if isinstance(chk, dict) and chk.get("value"):
        raw_type = (chk.get("type") or "MD5").upper().replace("-", "")
        algo = {
            "MD5": "md5",
            "SHA1": "sha1",
            "SHA256": "sha256",
            "SHA512": "sha512",
        }.get(raw_type, "md5")
        return chk["value"], algo
    if df.get("md5"):
        return df["md5"], "md5"
    return None, "md5"


def _is_ingested_tabular(df: dict) -> bool:
    """
    True se il file e' stato ingerito da Dataverse come tabellare, cioe' se
    esiste un ORIGINALE depositato (Stata/SPSS/CSV/xlsx...) da cui e' stata
    generata la versione .tab servita di default.

    Per questi file la pipeline scarica l'ORIGINALE (format=original), non la
    derivata .tab: e' l'oggetto autentico da conservare (OAIS) e, verificato
    empiricamente su dataverse.unimi.it, il checksum del manifest si riferisce
    proprio all'originale (calcolato al caricamento, prima dell'ingest) ->
    fixity forte. La derivata .tab, invece, e' rigenerata a ogni richiesta e
    ha checksum instabile.

    Il segnale affidabile e' la presenza dei campi original*, che Dataverse
    valorizza solo dopo un ingest riuscito.
    """
    return bool(df.get("originalFileName") or df.get("originalFileFormat"))


def _dest_relativa(file_info: dict, nome: str) -> Path:
    """
    Percorso del file DENTRO objects/, rispettando la struttura a cartelle.

    Dataverse organizza i file in sottocartelle tramite il campo
    `directoryLabel` (es. "NMR 1h/13C/pdata/1"), mentre `label` e' il solo nome
    del file. Ignorare directoryLabel appiattisce l'albero e i file omonimi in
    cartelle diverse SI SOVRASCRIVONO a vicenda: un dataset con 2150 file e 41
    label univoci lascerebbe su disco 41 file soli, senza alcun errore.

    Oltre alla perdita di dati, va preservata la struttura in se': per molti
    formati scientifici (dati NMR Bruker/Varian, output strumentali) la
    gerarchia di cartelle E' parte del dato e senza di essa i file non sono
    interpretabili.

    Per sicurezza si scartano i segmenti "." e ".." e i percorsi assoluti, che
    permetterebbero di scrivere fuori dalla cartella di destinazione.
    """
    dirlabel = (file_info.get("directoryLabel") or "").strip().strip("/")
    if not dirlabel:
        return Path(nome)
    parti = [seg for seg in dirlabel.split("/") if seg not in ("", ".", "..")]
    return Path(*parti, nome) if parti else Path(nome)


def download_file(file_info: dict, data_dir: Path,
                  percorsi_usati: set = None) -> tuple[Path | None, str]:
    """
    Scarica un singolo file del dataset.

    Restituisce (percorso_su_disco, rappresentazione) se il file e' presente
    a fine chiamata (scaricato o gia' presente e integro), (None, "") se no.
    rappresentazione: "nativo", "originale" (ingerito, format=original) o
    "derivata_tab" (fallback). Il percorso serve al manifest files.json delle
    minor release, che punta al contenuto conservato nella prima versione
    della major.
    """
    df      = file_info.get("dataFile", {})
    file_id = df.get("id")
    label   = file_info.get("label") or df.get("filename") or f"file_{file_id}"

    if file_id is None:
        print(f"  [ATTENZIONE] ID file mancante, salto: {label}")
        return None, ""

    # ── Scelta della rappresentazione da conservare ─────────────────────────
    # Per i file ingeriti come tabellari si conserva l'ORIGINALE depositato
    # (format=original), non la derivata .tab generata da Dataverse. I metadati
    # di integrita' e il nome del file seguono di conseguenza.
    ingested = _is_ingested_tabular(df)
    if ingested:
        orig_name     = df.get("originalFileName") or label
        dest          = data_dir / _dest_relativa(file_info, orig_name)
        expected_size = df.get("originalFileSize")
        params        = {"format": "original"}
        etichetta     = f"{orig_name} (originale di {label})"
        rappr         = "originale"
    else:
        dest          = data_dir / _dest_relativa(file_info, label)
        # NB: la dimensione compare come "fileSize" o "filesize" a seconda della
        # versione dell'API (stesso doppio controllo usato per il DCAT).
        expected_size = df.get("fileSize") or df.get("filesize")
        params        = None
        etichetta     = label
        rappr         = "nativo"

    # Per gli ingeriti il checksum del manifest si riferisce all'originale
    # (verificato empiricamente): e' quindi autoritativo su entrambi i rami.
    expected_hash, algo = _expected_checksum(df)

    # ── Disambiguazione dei nomi collidenti ─────────────────────────────────
    # Il nome su disco puo' collidere con quello di un altro file della stessa
    # versione, per due ragioni:
    #   (a) originalFileName non e' univoco: due file tabellari distinti possono
    #       condividerlo (due label diversi con lo stesso originalFileName);
    #   (b) il filesystem di destinazione e' CASE-INSENSITIVE: su drvfs/NTFS
    #       "S1B KLC1 1M.tif" e "S1B klc1 1M.tif" sono lo stesso file e il
    #       secondo sovrascrive il primo, anche se per Dataverse sono distinti.
    # In entrambi i casi il secondo file verrebbe perso in silenzio, o lo
    # skip-se-esiste lo scambierebbe per gia' scaricato. Il label e' invece
    # univoco nella versione: se il percorso (confrontato in minuscolo, per
    # coprire il caso (b)) risulta gia' assegnato, si disambigua inserendo il
    # label come sottocartella. Va fatto PRIMA dello skip.
    if percorsi_usati is not None:
        rel = dest.relative_to(data_dir)
        if str(rel).lower() in percorsi_usati:
            base_label = re.sub(r'[^\w.-]', '_', label)
            dest = data_dir / rel.parent / base_label / rel.name
            print(f"      [collisione nome] '{label}' disambiguato in "
                  f"{dest.relative_to(data_dir)}")
        percorsi_usati.add(str(dest.relative_to(data_dir)).lower())

    # ── Decisione di SKIP su file gia' presente ─────────────────────────────
    # La dimensione attesa e' il controllo di skip primario: il troncamento si
    # manifesta sempre come byte mancanti, e' un solo stat() e non rilegge
    # l'intero inventario a ogni run (rilevante su drvfs/Dropbox). L'hash resta
    # come fallback quando la dimensione non e' nota, e come verifica
    # post-download piu' sotto.
    if dest.exists() and dest.stat().st_size > 0:
        actual_size = dest.stat().st_size
        if expected_size is not None:
            if actual_size == expected_size:
                print(f"      [SKIP] Gia' presente (dimensione ok): {etichetta}")
                return dest, rappr
            print(f"      [RISCARICO] Dimensione non combacia "
                  f"(attesi {expected_size} B, trovati {actual_size} B): {etichetta}")
        elif expected_hash is not None:
            local_hash = _hash_file(dest, algo)
            if local_hash.lower() == expected_hash.lower():
                print(f"      [SKIP] Gia' presente ({algo.upper()} ok): {etichetta}")
                return dest, rappr
            print(f"      [RISCARICO] {algo.upper()} non combacia "
                  f"(atteso {expected_hash[:8]}..., trovato {local_hash[:8]}...): {etichetta}")
        else:
            print(f"      [SKIP] Gia' presente (nessuna verifica disponibile): {etichetta}")
            return dest, rappr

    url = f"{BASE_URL}/api/access/datafile/{file_id}"
    print(f"      Scarico: {etichetta} ...", end=" ", flush=True)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        r = get_with_retry(url, params=params, stream=True)
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                f.write(chunk)
        size_kb = dest.stat().st_size // 1024
    except Exception as e:
        # Caso noto: alcune installazioni/versioni Dataverse rispondono 404 a
        # format=original. Invece di fallire, si ripiega sulla derivata .tab
        # (modalita' degradata, tracciata a log), che e' comunque meglio di
        # nessun file. La verifica checksum non e' applicabile alla .tab.
        if ingested:
            print(f"ATTENZIONE (originale non disponibile: {e}) -> fallback .tab")
            return _download_tab_fallback(file_info, file_id, label, data_dir)
        print(f"ERRORE ({e})")
        return None, ""

    # ── Verifica di integrita' del file appena scaricato ────────────────────
    # Intercetta i troncamenti nel momento in cui avvengono: senza questo, un
    # file monco verrebbe marcato [SKIP] al run successivo ed entrerebbe nel
    # SIP come corruzione silenziosa. In caso di mismatch il file va rimosso,
    # cosi' il run seguente non lo salta e lo riscarica pulito.
    if expected_hash is not None:
        local_hash = _hash_file(dest, algo)
        if local_hash.lower() != expected_hash.lower():
            print(f"ERRORE ({algo.upper()} non combacia: "
                  f"atteso {expected_hash[:8]}..., ottenuto {local_hash[:8]}...)")
            try:
                dest.unlink()
            except OSError:
                pass
            return None, ""
    elif expected_size is not None and dest.stat().st_size != expected_size:
        print(f"ERRORE (dimensione post-download errata: "
              f"attesi {expected_size} B, ottenuti {dest.stat().st_size} B)")
        try:
            dest.unlink()
        except OSError:
            pass
        return None, ""

    print(f"OK ({size_kb} KB)")
    return dest, rappr


def _download_tab_fallback(file_info: dict, file_id: int, label: str,
                           data_dir: Path) -> tuple[Path | None, str]:
    """
    Fallback per i file ingeriti quando format=original non e' disponibile:
    scarica la derivata .tab. La verifica checksum NON e' applicabile (il
    checksum del manifest e' quello dell'originale, non della .tab), quindi si
    controlla solo che il file non sia vuoto. Modalita' degradata: il pacchetto
    conterra' la derivata invece dell'originale, ma il download non fallisce.
    """
    dest = data_dir / _dest_relativa(file_info, label)
    url  = f"{BASE_URL}/api/access/datafile/{file_id}"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        r = get_with_retry(url, stream=True)
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                f.write(chunk)
        size_kb = dest.stat().st_size // 1024
    except Exception as e:
        print(f"      ERRORE anche sul fallback .tab ({e})")
        return None, ""
    if dest.stat().st_size == 0:
        print("      ERRORE (fallback .tab vuoto)")
        try:
            dest.unlink()
        except OSError:
            pass
        return None, ""
    print(f"      [FALLBACK] salvata derivata .tab ({size_kb} KB, verifica checksum non applicabile): {label}")
    return dest, "derivata_tab"


# ── Generazione metadata.csv per Archivematica ───────────────────────────────

DC_VALID_PREFIXES = ("dc.", "dcterms.")
FORBIDDEN_CHARS   = re.compile(r'[\x00-\x1f\x7f]')


def _dc_value(fields: list[dict], field_type_name: str) -> str:
    for f in fields:
        if f.get("typeName") == field_type_name:
            val = f.get("value", "")
            if isinstance(val, str):
                return val.strip()
            if isinstance(val, list):
                parts = []
                for item in val:
                    if isinstance(item, str):
                        parts.append(item.strip())
                    elif isinstance(item, dict):
                        for sub in item.values():
                            if isinstance(sub, dict) and "value" in sub:
                                parts.append(str(sub["value"]).strip())
                return " | ".join(p for p in parts if p)
    return ""


def _dc_fields_from_version(version: dict) -> dict:
    citation = {}
    blocks   = version.get("metadataBlocks", {})
    if "citation" in blocks:
        for f in blocks["citation"].get("fields", []):
            citation[f["typeName"]] = f

    def get(name: str) -> str:
        return _dc_value(list(citation.values()), name)

    return {
        "title":       get("title"),
        "authors":     get("authorName") or get("author"),
        "date":        (get("productionDate") or get("distributionDate")
                        or version.get("releaseTime", "")[:10]),
        "description": get("dsDescription") or get("description"),
        "identifier":  version.get("datasetPersistentId", ""),
        "publisher":   get("publisher") or get("datasetContact"),
        "rights":      get("license") or get("termsOfUse") or "",
        "subjects":    get("subject") or get("keyword"),
    }


def _write_version_csv(version: dict, data_dir: Path, ver_meta_dir: Path) -> None:
    """Scrive metadata.csv DC per una singola versione."""
    dc           = _dc_fields_from_version(version)
    subjects_str = dc["subjects"] or ""

    # rglob e non iterdir: i file possono stare in sottocartelle (directoryLabel)
    files_in_objects = sorted(
        [f.relative_to(data_dir).as_posix()
         for f in data_dir.rglob("*") if f.is_file()]
    ) if data_dir.exists() else []

    fieldnames = ["filename", "dc.title", "dc.creator", "dc.date", "dc.description",
                  "dc.identifier", "dc.publisher", "dc.rights", "dc.subject", "dc.type"]

    targets = ([f"objects/{fn}" for fn in files_in_objects]
               if files_in_objects else ["objects/"])

    rows = [{"filename": fp, "dc.title": dc["title"], "dc.creator": dc["authors"],
             "dc.date": dc["date"], "dc.description": dc["description"],
             "dc.identifier": dc["identifier"], "dc.publisher": dc["publisher"],
             "dc.rights": dc["rights"], "dc.subject": subjects_str,
             "dc.type": "Dataset"} for fp in targets]

    with open(ver_meta_dir / "metadata.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"    [metadata] metadata.csv (versione) generato ({len(rows)} righe)")


def write_archivematica_metadata(versions: list[dict], doi_dir: Path,
                                 meta_dir: Path) -> None:
    """Genera <doi_dir>/metadata/metadata.csv per Archivematica (METS dmdSec)."""
    fieldnames = ["filename", "dc.title", "dc.creator", "dc.date", "dc.description",
                  "dc.identifier", "dc.publisher", "dc.rights", "dc.subject", "dc.type"]
    rows = []

    for version in versions:
        major = version.get("versionNumber", 0)
        minor = version.get("versionMinorNumber", 0)
        vtag  = version_tag(major, minor)
        dc    = _dc_fields_from_version(version)

        objects_dir      = doi_dir / "objects" / vtag / "objects"
        # rglob e non iterdir: i file possono stare in sottocartelle (directoryLabel)
        files_in_objects = sorted(
            [f.relative_to(objects_dir).as_posix()
             for f in objects_dir.rglob("*") if f.is_file()]
        ) if objects_dir.exists() else []

        # Solo file fisicamente presenti nel pacchetto: le minor in modalita'
        # solo_metadati non hanno objects/<vtag>/objects/ e non producono
        # righe (i loro metadati restano in objects/<vtag>/metadata/).
        targets = [f"objects/{vtag}/objects/{fname}" for fname in files_in_objects]

        for filepath in targets:
            rows.append({
                "filename":       filepath,
                "dc.title":       dc["title"],
                "dc.creator":     dc["authors"],
                "dc.date":        dc["date"],
                "dc.description": dc["description"],
                "dc.identifier":  dc["identifier"],
                "dc.publisher":   dc["publisher"],
                "dc.rights":      dc["rights"],
                "dc.subject":     dc["subjects"],
                "dc.type":        "Dataset",
            })

    csv_path = meta_dir / "metadata.csv"
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"  [metadata] metadata.csv generato ({len(rows)} righe, "
          f"{len(versions)} versione/i)")


def validate_metadata_csv(csv_path: Path) -> list[str]:
    """Valida metadata.csv. Restituisce lista di errori/avvisi."""
    issues = []
    try:
        raw = csv_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        return [f"[ERRORE] Encoding non UTF-8: {e}"]

    import io
    reader  = csv.DictReader(io.StringIO(raw))
    headers = reader.fieldnames or []

    if not headers:
        return ["[ERRORE] Il CSV e' vuoto o senza intestazione."]
    if headers[0] != "filename":
        issues.append(f'[ERRORE] Prima colonna deve essere "filename", trovato: "{headers[0]}"')
    for col in ("filename", "dc.title"):
        if col not in headers:
            issues.append(f'[ERRORE] Colonna obbligatoria mancante: "{col}"')
    for col in headers:
        if col == "filename":
            continue
        if not any(col.startswith(p) for p in DC_VALID_PREFIXES):
            issues.append(f'[AVVISO] Colonna non-Dublin Core "{col}".')

    rows = list(reader)
    if not rows:
        issues.append("[AVVISO] Il CSV non contiene righe di dati.")
        return issues

    for i, row in enumerate(rows, start=2):
        fn    = (row.get("filename") or "").strip()
        title = (row.get("dc.title") or "").strip()
        if fn and not fn.startswith("objects/"):
            issues.append(f'[ERRORE] Riga {i}: filename deve iniziare con "objects/", trovato: "{fn}"')
        if fn and FORBIDDEN_CHARS.search(fn):
            issues.append(f'[ERRORE] Riga {i}: filename contiene caratteri vietati: "{fn}"')
        if not title:
            issues.append(f'[AVVISO] Riga {i}: dc.title e\' vuoto.')

    return issues


def report_csv_validation(csv_path: Path) -> bool:
    """Esegue la validazione e stampa i risultati."""
    issues   = validate_metadata_csv(csv_path)
    errors   = [i for i in issues if i.startswith("[ERRORE]")]
    warnings = [i for i in issues if i.startswith("[AVVISO]")]

    if not issues:
        print(f"  [validazione] metadata.csv OK — nessun problema rilevato.")
        return True
    for w in warnings:
        print(f"  {w}")
    for e in errors:
        print(f"  {e}")
    if errors:
        print(f"  [validazione] {len(errors)} errore/i.")
        return False
    print(f"  [validazione] {len(warnings)} avviso/i — accettabile.")
    return True


# ── Controllo dataset vuoto ───────────────────────────────────────────────────

def _dataset_has_files(versions: list[dict]) -> tuple[bool, str]:
    """
    Controlla se almeno una versione del dataset contiene file scaricabili.
    Restituisce (True, "") se ci sono file, oppure (False, motivo) se vuoto.
    """
    if not versions:
        return False, "nessuna versione pubblica trovata"
    for v in versions:
        if v.get("files", []):
            return True, ""
    return False, (
        f"{len(versions)} versione/i trovata/e ma nessun file presente "
        f"(dataset vuoto o accesso ristretto)"
    )


# ── Elaborazione per versione ─────────────────────────────────────────────────

_NOTA_EXPORT_NON_ULTIMA = (
    "Export non richiesto: l'API /api/datasets/export di Dataverse restituisce "
    "solo l'ultima versione pubblicata (:latest-published). I metadati di "
    "questa versione sono in version_metadata.")


def _ultima_pubblicata(versions: list[dict]) -> tuple[int, int] | None:
    """(major, minor) dell'ultima versione RELEASED, None se non ce n'e'."""
    rel = [(v.get("versionNumber", 0), v.get("versionMinorNumber", 0))
           for v in versions if v.get("versionState") == "RELEASED"]
    return max(rel) if rel else None


def _nuovo_registro_major(vtag: str) -> dict:
    """
    Registro dei contenuti conservati per una major release.

      versione_riferimento : prima versione della major (quella scaricata)
      per_id               : dataFile.id -> voce (vedi _registra_contenuto)
      ids_precedenti       : id dei file della versione elaborata per ultima,
                             per segnalare i file rimossi in una minor
    """
    return {"versione_riferimento": vtag, "per_id": {}, "ids_precedenti": set()}


def _registra_contenuto(registro: dict, file_info: dict, dest: Path | None,
                        rappr: str, vtag: str, doi_dir: Path) -> dict:
    """
    Registra dove e' conservato il contenuto di un file (dest=None se il
    download non e' riuscito) e restituisce la voce registrata.
    """
    df = file_info.get("dataFile", {})
    chk_val, chk_algo = _expected_checksum(df)
    voce = {
        "percorso":         dest.relative_to(doi_dir).as_posix() if dest else None,
        "nome_su_disco":    dest.name if dest else None,
        "checksum":         chk_val,
        "algoritmo":        chk_algo,
        "label":            file_info.get("label") or df.get("filename"),
        "directoryLabel":   file_info.get("directoryLabel") or None,
        "versione":         vtag,
        "rappresentazione": rappr or None,
    }
    if df.get("id") is not None:
        registro["per_id"][df["id"]] = voce
    return voce


def _voce_manifest(file_info: dict, voce: dict) -> dict:
    """
    Riga di files.json: identita' e nome CORRENTI del file nella versione,
    piu' il punto del pacchetto in cui il suo contenuto e' conservato.
    "rinominato" confronta label/directoryLabel correnti con quelli che il
    file aveva nella versione in cui e' stato scaricato.
    """
    df = file_info.get("dataFile", {})
    chk_val, chk_algo = _expected_checksum(df)
    label    = file_info.get("label") or df.get("filename")
    dirlabel = file_info.get("directoryLabel") or None
    return {
        "id":                 df.get("id"),
        "label":              label,
        "directoryLabel":     dirlabel,
        "checksum":           ({"tipo": chk_algo, "valore": chk_val}
                               if chk_val else None),
        "nome_su_disco":      voce.get("nome_su_disco"),
        "percorso_contenuto": voce.get("percorso"),
        "versione_contenuto": voce.get("versione"),
        "rappresentazione":   voce.get("rappresentazione"),
        "rinominato":         (label, dirlabel) != (voce.get("label"),
                                                    voce.get("directoryLabel")),
    }


def process_version(doi: str, version: dict, doi_dir: Path,
                    meta_dir: Path, registro: dict, modalita: str,
                    ultima_pubblicata: bool = True) -> dict:
    """
    Elabora una singola versione di un dataset.

    ultima_pubblicata: True solo per l'ultima versione RELEASED del dataset.
    L'API di export (/api/datasets/export) restituisce solo quella: per le
    precedenti Dataverse 6.10.1 risponde 400 "for published versions only the
    latest (:latest-published) is supported". Per le altre versioni l'export
    non viene richiesto: dataverse.json contiene comunque version_metadata
    completo e schema.json non viene prodotto.

    modalita:
      "download"      prima versione pubblicata della major: i file vengono
                      scaricati in objects/<vtag>/objects/ come in passato;
      "solo_metadati" minor successive della stessa major: nessun download,
                      solo metadati e manifest files.json che rimanda ai
                      contenuti gia' conservati (registro della major).

    Salvaguardia: in "solo_metadati" un file con dataFile.id assente dal
    registro, o con checksum diverso da quello registrato, viene comunque
    scaricato in objects/<vtag>/objects/ e segnalato come [ANOMALIA]. La
    regola "nelle minor cambiano solo i metadati" e' verificata
    empiricamente (analizza_versioni.py), non garantita da Dataverse.
    """
    major     = version.get("versionNumber", 0)
    minor     = version.get("versionMinorNumber", 0)
    vtag      = version_tag(major, minor)
    ver_str   = f"{major}.{minor}"
    ver_state = version.get("versionState", "")
    rif       = registro["versione_riferimento"]

    result = {
        "version":              vtag,
        "state":                ver_state,
        "modalita":             modalita,
        "versione_riferimento": rif,
        "status":               "ok",
        "files_ok":             0,
        "files_riferiti":       0,
        "files_err":            0,
        "anomalie":             [],
        "error":                None,
    }

    print(f"  ── Versione {vtag} [{ver_state}] — "
          + ("download" if modalita == "download"
             else f"solo metadati (contenuti in {rif})"))

    # objects/<vtag>/objects/ viene creata da download_file solo se serve:
    # una minor senza anomalie non ha cartella dati.
    data_dir     = doi_dir / "objects" / vtag / "objects"
    ver_meta_dir = doi_dir / "objects" / vtag / "metadata"
    ver_meta_dir.mkdir(parents=True, exist_ok=True)

    # ── dataverse.json ────────────────────────────────────────────────────────
    dv_path = ver_meta_dir / "dataverse.json"
    if not dv_path.exists():
        if ultima_pubblicata:
            export   = get_version_export(doi, ver_str, exporter="dataverse_json")
            combined = {"version_metadata": version, "dataverse_export": export}
        else:
            combined = {
                "version_metadata":      version,
                "dataverse_export":      None,
                "dataverse_export_nota": _NOTA_EXPORT_NON_ULTIMA,
            }
        with open(dv_path, "w", encoding="utf-8") as f:
            json.dump(combined, f, ensure_ascii=False, indent=2)
        print(f"    [metadata] dataverse.json salvato")
    else:
        print(f"    [metadata] dataverse.json gia' presente, skip")

    # ── dcat.json (DCAT-AP generato localmente) ───────────────────────────────
    if EXPORT_DCAT:
        dcat_path = ver_meta_dir / "dcat.json"
        if not dcat_path.exists():
            try:
                dcat_text = build_dcat_from_version(doi, version)
                dcat_path.write_text(dcat_text, encoding="utf-8")
                print(f"    [metadata] dcat.json generato")
            except Exception as e:
                print(f"    [ATTENZIONE] Generazione DCAT non riuscita: {e}")
        else:
            print(f"    [metadata] dcat.json gia' presente, skip")

    # ── schema.json (Schema.org da API Dataverse) ─────────────────────────────
    if EXPORT_DCAT and not ultima_pubblicata:
        print(f"    [INFO] schema.json non prodotto: l'export Schema.org di "
              f"Dataverse e' disponibile solo per l'ultima versione pubblicata")
    elif EXPORT_DCAT:
        schema_path = ver_meta_dir / "schema.json"
        if not schema_path.exists():
            schema_data = get_version_export(doi, ver_str, exporter="schema.org")
            if schema_data:
                with open(schema_path, "w", encoding="utf-8") as f:
                    json.dump(schema_data, f, ensure_ascii=False, indent=2)
                print(f"    [metadata] schema.json salvato")
            else:
                print(f"    [metadata] schema.json non disponibile, skip")
        else:
            print(f"    [metadata] schema.json gia' presente, skip")

    # ── File del dataset ──────────────────────────────────────────────────────
    files = version.get("files", [])
    if not files:
        print(f"    [data] Nessun file in questa versione.")
    elif modalita == "download":
        print(f"    [data] {len(files)} file trovati, inizio download...")
    else:
        print(f"    [data] {len(files)} file: nessun download previsto, "
              f"verifica rispetto a {rif}...")

    manifest       = []
    percorsi_usati = set()   # percorsi gia' assegnati in questa versione
    ids_correnti   = set()
    for file_info in files:
        df       = file_info.get("dataFile", {})
        fid      = df.get("id")
        chk_val, _ = _expected_checksum(df)
        voce     = registro["per_id"].get(fid) if fid is not None else None
        percorso = _dest_relativa(file_info, file_info.get("label")
                                  or df.get("filename") or f"file_{fid}").as_posix()
        if fid is not None:
            ids_correnti.add(fid)

        # Va scaricato? Sempre in modalita' download; in solo_metadati solo se
        # il contenuto non e' gia' conservato (anomalia) o se il download nella
        # versione di riferimento non era riuscito (recupero).
        da_scaricare = modalita == "download"
        if not da_scaricare:
            anomalia = None
            if voce is None:
                anomalia = "file_assente_dal_riferimento"
            elif (chk_val and voce["checksum"]
                  and chk_val.lower() != voce["checksum"].lower()):
                anomalia = "contenuto_cambiato"
            if anomalia:
                print(f"    [ANOMALIA] {doi} {vtag}: {anomalia} — id {fid}, "
                      f"'{percorso}' — scarico comunque")
                result["anomalie"].append({"tipo": anomalia, "id": fid,
                                           "percorso": percorso})
                da_scaricare = True
            elif voce["percorso"] is None:
                print(f"    [AVVISO] contenuto di id {fid} non ottenuto in "
                      f"{voce['versione']}: tento il download in {vtag}")
                da_scaricare = True

        if not da_scaricare:
            result["files_riferiti"] += 1
            riga = _voce_manifest(file_info, voce)
            if riga["rinominato"]:
                vecchio = voce["label"]
                if voce["directoryLabel"]:
                    vecchio = f"{voce['directoryLabel']}/{vecchio}"
                print(f"      [rinomina] id {fid}: '{vecchio}' -> '{percorso}' "
                      f"(contenuto in {riga['percorso_contenuto']})")
            manifest.append(riga)
            continue

        dest, rappr = download_file(file_info, data_dir, percorsi_usati)
        if dest is not None:
            result["files_ok"] += 1
            voce = _registra_contenuto(registro, file_info, dest, rappr,
                                       vtag, doi_dir)
        else:
            result["files_err"] += 1
            nuova = _registra_contenuto({"per_id": {}}, file_info, None, "",
                                        vtag, doi_dir)
            # Si registra il fallimento solo se non c'e' gia' un contenuto
            # valido: cosi' le minor successive ritentano il download.
            if fid is not None and fid not in registro["per_id"]:
                registro["per_id"][fid] = nuova
            voce = nuova
        manifest.append(_voce_manifest(file_info, voce))

    # File presenti nella versione precedente della stessa major e assenti
    # da questa: nessun rischio di perdita (il contenuto resta conservato),
    # ma e' comunque una violazione della regola e va tracciata.
    if modalita == "solo_metadati":
        for fid in sorted(registro["ids_precedenti"] - ids_correnti):
            print(f"    [ANOMALIA] {doi} {vtag}: file_rimosso — id {fid} "
                  f"(nessun download necessario)")
            result["anomalie"].append({"tipo": "file_rimosso", "id": fid,
                                       "percorso": registro["per_id"]
                                       .get(fid, {}).get("percorso")})
    registro["ids_precedenti"] = ids_correnti

    if result["files_err"] > 0:
        result["status"] = "partial"

    # ── files.json: manifest dei file della versione ─────────────────────────
    # Sempre rigenerato: dipende dai percorsi effettivi nel pacchetto, che
    # possono cambiare fra un run e l'altro (es. download recuperati).
    files_json = {
        "doi":                  doi,
        "versione":             vtag,
        "modalita":             modalita,
        "versione_riferimento": rif,
        "nota": ("percorso_contenuto e' relativo alla radice del pacchetto; "
                 "label e directoryLabel sono quelli correnti in questa "
                 "versione, nome_su_disco quello con cui il contenuto e' "
                 "salvato in versione_contenuto"),
        "file":                 manifest,
    }
    with open(ver_meta_dir / "files.json", "w", encoding="utf-8") as f:
        json.dump(files_json, f, ensure_ascii=False, indent=2)
    print(f"    [metadata] files.json generato ({len(manifest)} file, "
          f"{result['files_riferiti']} rimandati a versioni precedenti)")

    # ── metadata.csv per questa versione ─────────────────────────────────────
    ver_csv_path = ver_meta_dir / "metadata.csv"
    if not ver_csv_path.exists():
        _write_version_csv(version, data_dir, ver_meta_dir)
    else:
        print(f"    [metadata] metadata.csv (versione) gia' presente, skip")

    return result


# ── Elaborazione per DOI ──────────────────────────────────────────────────────

def process_doi(doi: str, output_root: Path) -> dict:
    """Elabora un singolo DOI scaricando tutte le versioni disponibili."""
    result = {
        "doi":          doi,
        "status":       "ok",
        "versions":     [],
        "error":        None,
        "empty_reason": None,
        "bozze_escluse": 0,
        "anomalie":     0,
    }

    doi_dir = output_root / sanitize(doi)

    # Recupera tutte le versioni PRIMA di creare la directory
    print(f"  → Recupero lista versioni...")
    try:
        versions = get_all_versions(doi)
    except requests.exceptions.HTTPError as e:
        # NB: `is not None` e non `if e.response`: una Response 4xx/5xx e' falsy
        # (Response.__bool__ restituisce self.ok), quindi il ramo non scattava mai.
        msg = f"HTTP {e.response.status_code}" if e.response is not None else str(e)
        print(f"  [ERRORE] {msg}")
        result["status"] = "error"
        result["error"]  = msg
        return result
    except Exception as e:
        print(f"  [ERRORE] {e}")
        result["status"] = "error"
        result["error"]  = str(e)
        return result

    # ── Bozze escluse ─────────────────────────────────────────────────────────
    # Con la API key l'endpoint /versions restituisce anche l'eventuale bozza
    # (versionState DRAFT, senza numero di versione): non e' una versione
    # pubblicata e non va conservata. Senza questo filtro finirebbe in v0.0.
    #
    # Versioni ritirate (DEACCESSIONED): escluse da download e ingest, come
    # le bozze (decisione con il team Dataverse, 27/10/2026). Il filtro sta
    # prima dell'ordinamento e del calcolo delle major: se e' ritirata la
    # prima versione di una major, i file vengono scaricati nella prima
    # versione non ritirata della stessa major.
    esclusi  = ("DRAFT", "DEACCESSIONED")
    bozze    = [v for v in versions if v.get("versionState") == "DRAFT"]
    ritirate = [v for v in versions if v.get("versionState") == "DEACCESSIONED"]
    versions = [v for v in versions if v.get("versionState") not in esclusi]
    result["bozze_escluse"]    = len(bozze)
    result["ritirate_escluse"] = len(ritirate)
    if bozze:
        print(f"  [INFO] Bozza (DRAFT) presente: esclusa dal download.")
    for v in ritirate:
        print(f"  [INFO] Versione "
              f"{version_tag(v.get('versionNumber', 0), v.get('versionMinorNumber', 0))}"
              f" DEACCESSIONED: esclusa dal download.")

    if not versions:
        print(f"  [INFO] Nessuna versione pubblica trovata.")
        result["status"]       = "empty"
        result["empty_reason"] = "nessuna versione pubblica trovata"
        return result

    # Controlla se il dataset contiene file prima di creare la directory
    has_files, empty_reason = _dataset_has_files(versions)
    if not has_files:
        print(f"  [INFO] Dataset vuoto: {empty_reason}")
        print(f"  [INFO] Directory non creata.")
        result["status"]       = "empty"
        result["empty_reason"] = empty_reason
        return result

    # Dataset non vuoto: crea la directory e procedi
    doi_dir.mkdir(parents=True, exist_ok=True)

    versions.sort(key=lambda v: (v.get("versionNumber", 0),
                                 v.get("versionMinorNumber", 0)))

    print(f"  → {len(versions)} versione/i trovata/e: "
          + ", ".join(version_tag(v.get("versionNumber", 0),
                                  v.get("versionMinorNumber", 0))
                      for v in versions))

    meta_dir = doi_dir / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)

    # Una sola copia dei file per major: la prima versione pubblicata della
    # major (di norma x.0) scarica, le minor successive rimandano ad essa.
    registri: dict[int, dict] = {}
    ultima    = _ultima_pubblicata(versions)
    any_error = False
    for ver in versions:
        major = ver.get("versionNumber", 0)
        if major not in registri:
            registri[major] = _nuovo_registro_major(
                version_tag(major, ver.get("versionMinorNumber", 0)))
            modalita = "download"
        else:
            modalita = "solo_metadati"
        vres = process_version(
            doi, ver, doi_dir, meta_dir, registri[major], modalita,
            ultima_pubblicata=(major, ver.get("versionMinorNumber", 0)) == ultima)
        result["versions"].append(vres)
        if vres["status"] == "error":
            any_error = True
        elif vres["status"] == "partial" and result["status"] == "ok":
            result["status"] = "partial"

    if any_error and result["status"] == "ok":
        result["status"] = "partial"

    n_anomalie = sum(len(v["anomalie"]) for v in result["versions"])
    result["anomalie"] = n_anomalie
    if n_anomalie:
        print(f"  [ANOMALIA] {doi}: {n_anomalie} anomalia/e nelle minor release "
              f"(dettaglio in riepilogo_download.json)")

    # Genera metadata.csv unico per tutte le versioni (sempre rigenerato)
    write_archivematica_metadata(versions, doi_dir, meta_dir)
    csv_meta_path = meta_dir / "metadata.csv"
    valid = report_csv_validation(csv_meta_path)
    if not valid and result["status"] == "ok":
        result["status"] = "partial"

    return result


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Scarica le versioni pubblicate di dataset e metadati da "
                    "dataverse.unimi.it (file solo alla prima versione di ogni major)"
    )
    parser.add_argument(
        "--dois", default=DOIS_FILE,
        help=f"File con la lista dei DOI (default: {DOIS_FILE})"
    )
    parser.add_argument(
        "--output", default=None,
        help="Cartella di destinazione. Se omessa: variabile OUTPUT_DIR nel "
             ".env, oppure 'DATASET_TRASFERITI' come fallback."
    )
    parser.add_argument(
        "--apikey", default="",
        help="API key Dataverse (sovrascrive la variabile d'ambiente e la costante API_KEY)"
    )
    parser.add_argument(
        "--no-verify-ssl", action="store_true",
        help="Disabilita la verifica SSL verso Dataverse. "
             "Equivalente a DATAVERSE_SSL_VERIFY=false nel .env "
             "(SSL_VERIFY, riservata ad Archivematica, qui non ha effetto)"
    )
    parser.add_argument(
        "--dcat", action="store_true",
        help="Abilita l'esportazione DCAT-AP (dcat.json) e Schema.org (schema.json) "
             "per ogni versione. Equivalente a EXPORT_DCAT=true nel .env"
    )
    args = parser.parse_args()

    setup_logging()

    global _active_api_key, _ssl_verify, EXPORT_DCAT
    _active_api_key = resolve_api_key(args.apikey)

    _ssl_verify = DATAVERSE_SSL_VERIFY and not args.no_verify_ssl
    if not _ssl_verify:
        print("[AVVISO] Verifica certificato SSL verso Dataverse disabilitata.")
    if os.environ.get("SSL_VERIFY", "").lower() in ("false", "0", "no") and _ssl_verify:
        print("[INFO] SSL_VERIFY=false ignorata (vale per Archivematica): "
              "verso Dataverse la verifica resta attiva. "
              "Per disattivarla: DATAVERSE_SSL_VERIFY=false.")

    if args.dcat:
        EXPORT_DCAT = True

    dois        = load_dois(args.dois)
    output_dir  = args.output or OUTPUT_DIR
    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)

    key_display = ("*" * 6 + _active_api_key[-4:]) if len(_active_api_key) > 4 else \
                  ("(non impostata)" if not _active_api_key else "****")

    print(f"{'='*62}")
    print(f"  Dataverse UNIMI — Download automatico (file alle major release)")
    print(f"  Sorgente DOI : {args.dois} ({len(dois)} DOI)")
    print(f"  Destinazione : {output_root.resolve()}")
    print(f"  API key      : {key_display}")
    print(f"  SSL Dataverse: {_ssl_verify}")
    print(f"  Export DCAT  : {EXPORT_DCAT}")
    print(f"{'='*62}\n")

    summary = []

    for i, doi in enumerate(dois, 1):
        print(f"[{i}/{len(dois)}] DOI: {doi}")
        result = process_doi(doi, output_root)
        summary.append(result)

        icon    = {"ok": "✓", "partial": "⚠", "empty": "○"}.get(result["status"], "✗")
        tot_ok  = sum(v["files_ok"]  for v in result["versions"])
        tot_rif = sum(v["files_riferiti"] for v in result["versions"])
        tot_err = sum(v["files_err"] for v in result["versions"])
        print(
            f"  {icon} Stato: {result['status']} | "
            f"Versioni: {len(result['versions'])} | "
            f"File scaricati/presenti: {tot_ok} | Rimandati: {tot_rif} | "
            f"Errori file: {tot_err}"
            + (f" | Anomalie: {result['anomalie']}" if result.get("anomalie") else "")
            + (f" | Bozza esclusa" if result.get("bozze_escluse") else "")
        )
        if result.get("empty_reason"):
            print(f"  Motivo: {result['empty_reason']}")
        if result["error"]:
            print(f"  Dettaglio errore: {result['error']}")
        print()

        if i < len(dois):
            time.sleep(PAUSE_BETWEEN_DOIS)

    # Riepilogo JSON completo
    summary_path = output_root / "riepilogo_download.json"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    # Report DOI vuoti (aggiornamento incrementale)
    empty_records = [
        {
            "doi":          r["doi"],
            "empty_reason": r.get("empty_reason", ""),
            "rilevato_il":  datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        for r in summary if r["status"] == "empty"
    ]

    empty_path = output_root / "doi_vuoti.json"
    if empty_records:
        existing: dict = {}
        if empty_path.exists():
            try:
                for rec in json.loads(empty_path.read_text(encoding="utf-8")):
                    existing[rec["doi"]] = rec
            except Exception:
                pass
        for rec in empty_records:
            existing[rec["doi"]] = rec
        empty_path.write_text(
            json.dumps(list(existing.values()), ensure_ascii=False, indent=2),
            encoding="utf-8"
        )

    ok      = sum(1 for r in summary if r["status"] == "ok")
    partial = sum(1 for r in summary if r["status"] == "partial")
    errors  = sum(1 for r in summary if r["status"] == "error")
    empty   = sum(1 for r in summary if r["status"] == "empty")
    con_anomalie = sum(1 for r in summary if r.get("anomalie"))

    print(f"{'='*62}")
    print(f"  RIEPILOGO FINALE")
    print(f"  Completati  : {ok}")
    print(f"  Parziali    : {partial}")
    print(f"  Errori      : {errors}")
    print(f"  Vuoti       : {empty}")
    print(f"  Con anomalie: {con_anomalie}" + ("  <- verificare [ANOMALIA] nel log"
                                             if con_anomalie else ""))
    print(f"  Riepilogo   : {summary_path}")
    if empty_records:
        print(f"  DOI vuoti   : {empty_path}")
    print(f"{'='*62}")


if __name__ == "__main__":
    main()
