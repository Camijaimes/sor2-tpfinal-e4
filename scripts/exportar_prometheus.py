#!/usr/bin/env python3
#
# TP Final SOR2 - E4 | Exporta los datos originales de Prometheus (se corre en VM2 e4-mon)
#
# Guarda las muestras crudas (con su timestamp real, sin interpolar) de las series
# usadas en el análisis, para poder reproducirlo sin la instancia de monitoreo.
# También guarda metadatos: versión, retención, reglas cargadas y primer dato disponible.
#
# Uso:
#   python3 exportar_prometheus.py --out prometheus_raw
#   (por defecto exporta desde el primer dato hasta el 28/11/2026 05:00)
#
import argparse, csv, gzip, json, os, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

TZ = timezone(timedelta(hours=-3))
SERIES = {   # archivo -> selector
    "probe_success":          'probe_success{job="blackbox_https"}',
    "probe_duration_seconds": 'probe_duration_seconds{job="blackbox_https"}',
    "up_blackbox":            'up{job="blackbox_https"}',
    "reglas_e4":              '{__name__=~"e4:.+"}',
    "alertas_estado":         'ALERTS',
}
BLOQUE_S = 6 * 3600          # se pide de a 6 horas para no generar respuestas enormes


def get(prom, ruta, params=None):
    url = f"{prom}{ruta}" + ("?" + urllib.parse.urlencode(params) if params else "")
    with urllib.request.urlopen(url, timeout=120) as r:
        d = json.load(r)
    if d.get("status") != "success":
        raise RuntimeError(d)
    return d["data"]


def etiqueta(m):
    nombre = m.get("__name__", "")
    resto = ",".join(f'{k}="{v}"' for k, v in sorted(m.items()) if k != "__name__")
    return nombre, resto


def exportar(prom, selector, ini, fin, ruta):
    filas = 0
    primero = None
    with gzip.open(ruta, "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "hora", "metrica", "etiquetas", "valor"])
        t = ini
        while t < fin:
            hasta = min(t + BLOQUE_S, fin)
            datos = get(prom, "/api/v1/query", {"query": f"{selector}[{int(hasta - t)}s]", "time": hasta})
            for serie in datos["result"]:
                nombre, resto = etiqueta(serie["metric"])
                for ts, v in serie["values"]:
                    ts = float(ts)
                    w.writerow([f"{ts:.3f}", datetime.fromtimestamp(ts, TZ).isoformat(), nombre, resto, v])
                    filas += 1
                    primero = ts if primero is None else min(primero, ts)
            t = hasta
    return filas, primero


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prom", default="http://localhost:9090")
    ap.add_argument("--out", default="prometheus_raw")
    ap.add_argument("--inicio", default=None, help="ISO; por defecto, el primer dato de la TSDB")
    ap.add_argument("--fin", default="2026-11-28T05:00:00-03:00")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    prom = a.prom.rstrip("/")

    menor = get(prom, "/api/v1/query", {"query": "prometheus_tsdb_lowest_timestamp_seconds"})
    ini_tsdb = float(menor["result"][0]["value"][1]) if menor["result"] else None
    if a.inicio:
        ini = datetime.fromisoformat(a.inicio).timestamp()
    elif ini_tsdb is not None:
        ini = ini_tsdb
    else:
        raise SystemExit("No se pudo leer el primer dato de la TSDB: indicar --inicio")
    fin = datetime.fromisoformat(a.fin).timestamp()

    meta = {
        "exportado": datetime.now(TZ).isoformat(),
        "rango_exportado": [datetime.fromtimestamp(ini, TZ).isoformat(), a.fin],
        "tsdb_primer_dato": datetime.fromtimestamp(ini_tsdb, TZ).isoformat() if ini_tsdb else None,
        "version": get(prom, "/api/v1/status/buildinfo"),
        "retencion": get(prom, "/api/v1/status/flags").get("storage.tsdb.retention.time"),
        "series": {},
    }
    for archivo, selector in SERIES.items():
        ruta = os.path.join(a.out, f"{archivo}.csv.gz")
        filas, primero = exportar(prom, selector, ini, fin, ruta)
        meta["series"][archivo] = {"selector": selector, "muestras": filas,
                                   "primera_muestra": datetime.fromtimestamp(primero, TZ).isoformat() if primero else None}
        print(f"{archivo:24s} {filas:8d} muestras  (desde {meta['series'][archivo]['primera_muestra']})")

    with open(os.path.join(a.out, "reglas_cargadas.json"), "w") as f:
        json.dump(get(prom, "/api/v1/rules"), f, indent=1, ensure_ascii=False)
    with open(os.path.join(a.out, "metadatos.json"), "w") as f:
        json.dump(meta, f, indent=1, ensure_ascii=False)
    print(f"\nPrimer dato en Prometheus: {meta['tsdb_primer_dato']}  |  retención: {meta['retencion']}")
    print(f"Archivos en {a.out}/")


if __name__ == "__main__":
    main()
