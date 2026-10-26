#!/usr/bin/env bash
# Download di tutti i lotti della ri-acquisizione.
# Non tocca Archivematica: scrive solo file su disco.
#
# Uso:
#   ./scarica_tutti_lotti.sh <destinazione>
#   (in alternativa: TS=<destinazione> ./scarica_tutti_lotti.sh)
#
# Variabili facoltative:
#   SALTA="89 110"     lotti da non scaricare (numero come nel nome del file
#                      lotti/dois_lotto_NN.txt)
#   MIN_LIBERO_GB=50   spazio libero minimo sulla destinazione: se prima di
#                      un lotto lo spazio e' sotto la soglia, il ciclo si ferma
#
# Ripresa: i lotti che hanno gia' riepilogo_download.json nella destinazione
# sono considerati scaricati e vengono saltati, quindi dopo un'interruzione
# basta rilanciare lo script.

cd "$(dirname "$0")" || exit 1
TS="${1:-${TS:-}}"
SALTA="${SALTA:-}"
MIN_LIBERO_GB="${MIN_LIBERO_GB:-50}"

if [ -z "$TS" ]; then
    echo "Uso: $0 <destinazione>   (oppure variabile TS)" >&2
    exit 2
fi
if [ ! -d "$TS" ] || [ ! -w "$TS" ]; then
    echo "Destinazione inesistente o non scrivibile: $TS" >&2
    exit 2
fi
mkdir -p logs

echo "avvio: $(date '+%F %T')"
echo "destinazione: $TS"
echo "lotti saltati: ${SALTA:-nessuno}"
echo "spazio libero minimo: ${MIN_LIBERO_GB} GB"
echo

for f in lotti/dois_lotto_*.txt; do
    n=$(basename "$f" .txt | sed 's/dois_lotto_//')

    if [[ " $SALTA " == *" $n "* ]]; then
        echo "LOTTO_$n: saltato (SALTA)"
        continue
    fi
    if [ -f "$TS/LOTTO_$n/riepilogo_download.json" ]; then
        echo "LOTTO_$n: gia' scaricato (riepilogo_download.json presente), saltato"
        continue
    fi

    libero=$(df --output=avail -BG "$TS" | tail -1 | tr -dc '0-9')
    if [ "$libero" -lt "$MIN_LIBERO_GB" ]; then
        echo "STOP prima di LOTTO_$n: liberi ${libero} GB, soglia ${MIN_LIBERO_GB} GB"
        break
    fi

    echo "===== LOTTO_$n  ($(date '+%F %T'), liberi ${libero} GB) ====="

    python3 scarica_dataverse.py --dois "$f" \
        --output "$TS/LOTTO_$n" --dcat > "logs/lotto${n}_dl.log" 2>&1
    rc=$?

    err=$(grep -cE "ERRORE|\[FALLBACK\]" "logs/lotto${n}_dl.log")
    tab=$(find "$TS/LOTTO_$n" -name "*.tab" 2>/dev/null | wc -l)
    fil=$(find "$TS/LOTTO_$n" -path "*/objects/*" -type f \
            -not -path "*/metadata/*" 2>/dev/null | wc -l)

    echo "LOTTO_$n: exit=$rc  errori/fallback=$err  file_tab=$tab  file_scaricati=$fil"
    [ "$rc" -ne 0 ] || [ "$err" -ne 0 ] || [ "$tab" -ne 0 ] \
        && echo "  >>> DA CONTROLLARE: logs/lotto${n}_dl.log"
    echo
done

echo "fine: $(date '+%F %T')"
