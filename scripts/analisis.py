#!/usr/bin/env python3
#
# TP Final SOR2 - E4 | Análisis de la campaña de incidentes (se corre en VM2 e4-mon)
#
# Cruza tres fuentes:
#   1) inyecciones.csv  (VM1): instante real de inyección y restauración de cada episodio
#   2) notificaciones.jsonl (VM2): hora de activación de cada alerta (startsAt) y de
#      recepción de su notificación
#   3) Prometheus (VM2): sondeos (primera falla observada, duración) y presupuesto consumido
#
# Calcula por episodio y alerta: tiempo de detección, de notificación y de resolución;
# cantidad de alertas; presupuesto consumido. Genera tablas CSV y gráficos PNG en results/.
#
# Uso:
#   python3 analisis.py --inyecciones inyecciones.csv \
#   --notificaciones /var/log/e4/notificaciones.jsonl --out results
# 
import argparse, csv, json, os, sys, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

TZ = timezone(timedelta(hours=-3))
JOB = 'job="blackbox_https"'
PRESUPUESTO_S = {"disponibilidad": 40320 * 60 * 0.005,   # 201,6 min = 12096 s
                 "experiencia":    40320 * 60 * 0.01}    # 403,2 min = 24192 s
ALERTAS = {  # alerta -> (política, SLI)
    "A_Indisponibilidad":       ("A", "disponibilidad"),
    "A_LatenciaAlta":           ("A", "experiencia"),
    "B_Disponibilidad_Rapida":  ("B", "disponibilidad"),
    "B_Disponibilidad_Lenta":   ("B", "disponibilidad"),
    "B_Experiencia_Rapida":     ("B", "experiencia"),
    "B_Experiencia_Lenta":      ("B", "experiencia"),
}
VENTANA_POST_S = 45 * 60   # se buscan alertas hasta 45 min después de la restauración


# funciones auxiliares
def iso_a_epoch(s):
    """Convierte un ISO-8601 (con nanosegundos o 'Z') a epoch en segundos."""
    if not s or s.startswith("0001-01-01"):
        return None
    s = s.replace("Z", "+00:00")
    if "." in s:                               # recorta a microsegundos
        base, resto = s.split(".", 1)
        frac = ""
        for ch in resto:                       # solo los dígitos iniciales (no los del huso)
            if not ch.isdigit():
                break
            frac += ch
        tz = resto[len(frac):]
        s = f"{base}.{frac[:6]}{tz}"
    return datetime.fromisoformat(s).timestamp()


def hora(epoch):
    return datetime.fromtimestamp(epoch, TZ).strftime("%H:%M:%S") if epoch else ""


class Prom:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def _get(self, ruta, params):
        q = urllib.parse.urlencode(params)
        with urllib.request.urlopen(f"{self.url}{ruta}?{q}", timeout=30) as r:
            d = json.load(r)
        if d.get("status") != "success":
            raise RuntimeError(d)
        return d["data"]["result"]

    def instante(self, consulta, t):
        """Valor escalar de una consulta en el instante t (None si no hay datos)."""
        res = self._get("/api/v1/query", {"query": consulta, "time": t})
        return float(res[0]["value"][1]) if res else None

    def rango(self, consulta, ini, fin, paso=15):
        """Lista de (epoch, valor) de la primera serie devuelta."""
        res = self._get("/api/v1/query_range",
                        {"query": consulta, "start": ini, "end": fin, "step": paso})
        return [(float(t), float(v)) for t, v in res[0]["values"]] if res else []


# leo los logs
def leer_episodios(ruta):
    """Devuelve una lista de episodios con inyección, restauración y RTT (si hay)."""
    eps = {}
    with open(ruta) as f:
        for fila in csv.DictReader(f):
            inc, rep, ev = fila["incidente"], fila["repeticion"], fila["evento"]
            if inc not in ("I", "II"):
                continue                       # ignora inicio/fin de campaña y 'abortado'
            e = eps.setdefault((inc, int(rep)), {"incidente": inc, "rep": int(rep)})
            t = float(fila["epoch"])
            if ev == "inyeccion":
                e["t0"] = t
                if "RTT previo" in fila["detalle"]:
                    e["rtt_previo_ms"] = fila["detalle"].split("RTT previo ")[1].split(" ")[0]
            elif ev == "restauracion":
                e["t_rest"] = t
            elif ev == "rtt_durante":
                e["rtt_durante_ms"] = fila["detalle"].split("netem ")[1].split(" ")[0]
    completos = [e for e in eps.values() if "t0" in e and "t_rest" in e]
    return sorted(completos, key=lambda e: e["t0"])


def leer_notificaciones(ruta):
    filas = []
    with open(ruta) as f:
        for linea in f:
            linea = linea.strip()
            if not linea:
                continue
            n = json.loads(linea)
            if n.get("politica") not in ("A", "B"):
                continue                       # descarta pruebas y alertas meta
            filas.append({
                "alerta": n["alerta"], "estado": n["estado"],
                "recibido": iso_a_epoch(n["recibido"]),
                "inicio_regla": iso_a_epoch(n.get("inicio_regla")),
                "fin_regla": iso_a_epoch(n.get("fin_regla")),
            })
    return pd.DataFrame(filas)


# análisis de tiempos, alertas y presupuesto consumido
def analizar_episodio(e, notif, prom):
    t0, tr = e["t0"], e["t_rest"]
    fin_busqueda = tr + VENTANA_POST_S
    filas = []

    for alerta, (pol, sli) in ALERTAS.items():
        fila = {"incidente": e["incidente"], "rep": e["rep"], "alerta": alerta,
                "politica": pol, "sli": sli, "detectada": "no",
                "t_deteccion_s": None, "t_notificacion_s": None,
                "t_apagado_tras_restauracion_s": None, "nota": ""}
        if not notif.empty:
            n = notif[notif["alerta"] == alerta]
            disp = n[(n["estado"] == "firing") & (n["inicio_regla"] >= t0 - 1) &
                     (n["inicio_regla"] <= fin_busqueda)]
            # valida si quedó disparada desde un episodio anterior (sin resolverse antes de t0)
            previas = n[(n["estado"] == "firing") & (n["inicio_regla"] < t0 - 1) &
                        (n["inicio_regla"] > t0 - 6 * 3600)]
            resueltas = n[(n["estado"] == "resolved") & (n["fin_regla"] < t0)]
            previa = previas[~previas["inicio_regla"].round(0).isin(resueltas["inicio_regla"].round(0))]
            if not disp.empty:
                p = disp.sort_values("inicio_regla").iloc[0]
                fila.update(detectada="sí",
                            t_deteccion_s=round(p["inicio_regla"] - t0, 1),
                            t_notificacion_s=round(p["recibido"] - t0, 1),
                            hora_deteccion=hora(p["inicio_regla"]))
                res = n[(n["estado"] == "resolved") &
                        (n["inicio_regla"].round(0) == round(p["inicio_regla"], 0))]
                if not res.empty:
                    r = res.iloc[0]
                    fin = r["fin_regla"] or r["recibido"]
                    fila["t_apagado_tras_restauracion_s"] = round(fin - tr, 1)
            elif not previa.empty:
                fila["nota"] = "activa desde antes del episodio (revisar)"
        filas.append(fila)

    # Primera evidencia en las métricas
    if e["incidente"] == "I":
        serie = prom.rango(f"probe_success{{{JOB}}}", t0 - 15, tr + 60)
        malas = [t for t, v in serie if t >= t0 and v == 0]
    else:
        serie = prom.rango(f"probe_duration_seconds{{{JOB}}}", t0 - 15, tr + 60)
        malas = [t for t, v in serie if t >= t0 and v > 0.5]
    primera = (min(malas) - t0) if malas else None

    # Presupuesto consumido por el episodio (sondeos malos x 15 s / presupuesto)
    t_fin = tr + 120
    d = int(t_fin - t0 + 15)
    fallas_disp = prom.instante(
        f"count_over_time(probe_success{{{JOB}}}[{d}s]) - sum_over_time(probe_success{{{JOB}}}[{d}s])", t_fin)
    fallas_exp = prom.instante(
        f"count_over_time(e4:sli_experiencia:ok[{d}s]) - sum_over_time(e4:sli_experiencia:ok[{d}s])", t_fin)
    dur_media = prom.instante(f"avg_over_time(probe_duration_seconds{{{JOB}}}[{int(tr - t0)}s])", tr)
    dur_p50 = prom.instante(f"quantile_over_time(0.5, probe_duration_seconds{{{JOB}}}[{int(tr - t0)}s])", tr)

    resumen = {
        "incidente": e["incidente"], "rep": e["rep"],
        "inyeccion": hora(t0), "restauracion": hora(tr),
        "primera_evidencia_s": round(primera, 1) if primera is not None else None,
        "sondeos_fallidos_disp": int(fallas_disp or 0),
        "presupuesto_disp_%": round((fallas_disp or 0) * 15 / PRESUPUESTO_S["disponibilidad"] * 100, 2),
        "sondeos_no_satisf_exp": int(fallas_exp or 0),
        "presupuesto_exp_%": round((fallas_exp or 0) * 15 / PRESUPUESTO_S["experiencia"] * 100, 2),
        "duracion_media_sondeo_s": round(dur_media, 3) if dur_media is not None else None,
        "duracion_mediana_sondeo_s": round(dur_p50, 3) if dur_p50 is not None else None,
        "rtt_previo_ms": e.get("rtt_previo_ms", ""), "rtt_durante_ms": e.get("rtt_durante_ms", ""),
        "alertas_A": sum(1 for f in filas if f["politica"] == "A" and f["detectada"] == "sí"),
        "alertas_B": sum(1 for f in filas if f["politica"] == "B" and f["detectada"] == "sí"),
    }
    return filas, resumen, serie


#gráficos, los dibuja en png
def grafico_deteccion(df, out):
    for inc, titulo in (("I", "Incidente I: indisponibilidad"), ("II", "Incidente II: latencia")):
        sub = df[(df["incidente"] == inc)]
        if sub.empty:
            continue
        fig, ax = plt.subplots(figsize=(9, 4.5))
        alertas = list(ALERTAS)
        for i, a in enumerate(alertas):
            pts = sub[sub["alerta"] == a]
            det = pts[pts["detectada"] == "sí"]
            color = "#1f77b4" if ALERTAS[a][0] == "A" else "#d62728"
            ax.scatter([i] * len(det), det["t_deteccion_s"] / 60, color=color, s=60, zorder=3)
            nd = len(pts) - len(det)
            if nd:
                ax.text(i, 0.2, f"{nd} no detect.", ha="center", fontsize=8, color="gray")
        ax.set_xticks(range(len(alertas)))
        ax.set_xticklabels([a.replace("_", "\n", 1) for a in alertas], fontsize=8)
        ax.set_ylabel("Tiempo de detección (min)")
        ax.set_title(f"{titulo}: tiempo desde la inyección hasta la alerta (cada punto = 1 episodio)")
        ax.axhline(10, ls="--", color="gray", lw=0.8)
        ax.text(len(alertas) - 0.5, 10.1, "fin de la falla (10 min)", ha="right", fontsize=8, color="gray")
        ax.grid(axis="y", alpha=0.3)
        fig.tight_layout()
        fig.savefig(os.path.join(out, f"deteccion_incidente_{inc}.png"), dpi=150)
        plt.close(fig)


def grafico_episodios(eps, series, df, out):
    for inc in ("I", "II"):
        lista = [e for e in eps if e["incidente"] == inc]
        if not lista:
            continue
        fig, axs = plt.subplots(len(lista), 1, figsize=(9, 2.6 * len(lista)), squeeze=False)
        for ax, e in zip(axs[:, 0], lista):
            s = series[(inc, e["rep"])]
            if s:
                ax.plot([(t - e["t0"]) / 60 for t, _ in s], [v for _, v in s], color="black", lw=1)
            ax.axvspan(0, (e["t_rest"] - e["t0"]) / 60, color="orange", alpha=0.15, label="falla inyectada")
            sub = df[(df["incidente"] == inc) & (df["rep"] == e["rep"]) & (df["detectada"] == "sí")]
            for _, f in sub.iterrows():
                c = "#1f77b4" if f["politica"] == "A" else "#d62728"
                ax.axvline(f["t_deteccion_s"] / 60, color=c, ls="--", lw=1)
                ax.text(f["t_deteccion_s"] / 60, ax.get_ylim()[1] * 0.92, f["alerta"], rotation=90,
                        fontsize=6, color=c, va="top")
            ax.set_title(f"Episodio {inc}.{e['rep']} (inyección {hora(e['t0'])})", fontsize=9)
            ax.set_ylabel("probe_success" if inc == "I" else "duración (s)", fontsize=8)
        axs[-1, 0].set_xlabel("Minutos desde la inyección (azul = política A, rojo = política B)")
        fig.subplots_adjust(hspace=0.6, bottom=0.1, top=0.92)
        fig.savefig(os.path.join(out, f"episodios_incidente_{inc}.png"), dpi=150)
        plt.close(fig)


# main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inyecciones", required=True)
    ap.add_argument("--notificaciones", default="/var/log/e4/notificaciones.jsonl")
    ap.add_argument("--prom", default="http://localhost:9090")
    ap.add_argument("--out", default="results")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    eps = leer_episodios(a.inyecciones)
    notif = leer_notificaciones(a.notificaciones)
    prom = Prom(a.prom)
    print(f"Episodios completos: {len(eps)} | notificaciones A/B: {len(notif)}")

    filas, resumenes, series = [], [], {}
    for e in eps:
        f, r, s = analizar_episodio(e, notif, prom)
        filas += f
        resumenes.append(r)
        series[(e["incidente"], e["rep"])] = s

    df = pd.DataFrame(filas)
    rs = pd.DataFrame(resumenes)
    df.to_csv(os.path.join(a.out, "alertas_por_episodio.csv"), index=False)
    rs.to_csv(os.path.join(a.out, "resumen_episodios.csv"), index=False)

    # Resumen por incidente y alerta (solo cuando se disparó)
    det = df[df["detectada"] == "sí"]
    agg = (df.groupby(["incidente", "alerta", "politica"])
             .agg(episodios=("rep", "count"), detectados=("detectada", lambda x: (x == "sí").sum()))
             .reset_index())
    if not det.empty:
        tiempos = (det.groupby(["incidente", "alerta"])
                      .agg(deteccion_media_s=("t_deteccion_s", "mean"),
                           deteccion_min_s=("t_deteccion_s", "min"),
                           deteccion_max_s=("t_deteccion_s", "max"),
                           notificacion_media_s=("t_notificacion_s", "mean"),
                           apagado_medio_s=("t_apagado_tras_restauracion_s", "mean"))
                      .round(1).reset_index())
        agg = agg.merge(tiempos, on=["incidente", "alerta"], how="left")
    agg.to_csv(os.path.join(a.out, "resumen_por_alerta.csv"), index=False)

    grafico_deteccion(df, a.out)
    grafico_episodios(eps, series, df, a.out)

    pd.set_option("display.width", 200, "display.max_columns", 20)
    print("\n== Resumen por episodio ==\n", rs.to_string(index=False))
    print("\n== Resumen por alerta ==\n", agg.to_string(index=False))
    print(f"\nArchivos generados en {a.out}/")


if __name__ == "__main__":
    main()
