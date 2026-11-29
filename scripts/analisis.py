#!/usr/bin/env python3
#
# TP Final SOR2 - E4 | Análisis de la campaña de incidentes
#
# Cruza tres fuentes:
#   1) inyecciones.csv (VM1): instante real de inyección y restauración de cada episodio
#   2) notificaciones.jsonl (VM2): activación de cada alerta (startsAt / endsAt según
#      Prometheus) y hora de recepción del webhook
#   3) muestras crudas de Prometheus: sondeos y estado de las alertas (ALERTS)
#
# Tiempos de un episodio (todos medidos desde la inyección o la restauración):
#   primera evidencia   = inicio del primer sondeo afectado (y cuándo terminó)
#   detección           = startsAt de la alerta (paso a firing en Prometheus)
#   webhook             = llegada de la notificación al receptor propio
#   recuperación        = fin del primer sondeo correcto después de restaurar
#   apagado             = endsAt de la alerta resuelta
#   Telegram no se usa para medir (depende de internet); su hora, con resolución de 1 s,
#   se comparó aparte con el webhook en results/telegram_vs_webhook.csv.
#
# Las muestras se leen de los archivos exportados con exportar_prometheus.py (--datos),
# así el análisis se reproduce sin la instancia de monitoreo, o directamente de
# Prometheus (--prom). En ambos casos se usan los timestamps reales de cada sondeo.
#
# Criterio para datos ausentes: un valor que no se pudo calcular queda vacío y se
# marca en la columna "calidad_datos"; nunca se reemplaza por cero.
#
# Uso:
#   python3 analisis.py --inyecciones results/inyecciones.csv \
#       --notificaciones results/notificaciones.jsonl --datos results/prometheus --out results
#
import argparse, csv, gzip, json, os, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

TZ = timezone(timedelta(hours=-3))
PASO = 15                                   # intervalo de sondeo (s)
UMBRAL_LAT = 0.5                            # límite del SLO de experiencia (s)
PRESUPUESTO_S = {"disponibilidad": 40320 * 60 * 0.005,   # 201,6 min = 12096 s
                 "experiencia":    40320 * 60 * 0.01}    # 403,2 min = 24192 s
ALERTAS = {  # alerta -> (política, SLI, regla)
    "A_Indisponibilidad":       ("A", "disponibilidad", "umbral 60 s"),
    "A_LatenciaAlta":           ("A", "experiencia",    "umbral 60 s"),
    "B_Disponibilidad_Rapida":  ("B", "disponibilidad", "rápida 1h/5m"),
    "B_Disponibilidad_Lenta":   ("B", "disponibilidad", "lenta 6h/30m"),
    "B_Experiencia_Rapida":     ("B", "experiencia",    "rápida 1h/5m"),
    "B_Experiencia_Lenta":      ("B", "experiencia",    "lenta 6h/30m"),
}
SLI_AFECTADO = {"I": "disponibilidad", "II": "experiencia"}
VENTANA_POST_S = 45 * 60    # se buscan alertas hasta 45 min después de la restauración
HUECO_S = 60                # más de 60 s sin sondeos se considera un hueco de datos


# ---------------------------------------------------------------- utilidades
def iso_a_epoch(s):
    """Convierte un ISO-8601 (con nanosegundos o 'Z') a epoch en segundos."""
    if not s or s.startswith("0001-01-01"):
        return None
    s = s.replace("Z", "+00:00")
    if "." in s:
        base, resto = s.split(".", 1)
        frac = ""
        for ch in resto:
            if not ch.isdigit():
                break
            frac += ch
        s = f"{base}.{frac[:6]}{resto[len(frac):]}"
    return datetime.fromisoformat(s).timestamp()


def hora(epoch):
    return datetime.fromtimestamp(epoch, TZ).strftime("%H:%M:%S") if epoch is not None else ""


def r1(x):
    return None if x is None else round(x, 1)


# ---------------------------------------------------------------- fuentes de datos
def leer_datos_exportados(carpeta):
    """Lee los CSV comprimidos de exportar_prometheus.py."""
    def cargar(nombre):
        ruta = os.path.join(carpeta, f"{nombre}.csv.gz")
        if not os.path.exists(ruta):
            return pd.DataFrame(columns=["timestamp", "metrica", "etiquetas", "valor"])
        return pd.read_csv(ruta, usecols=["timestamp", "metrica", "etiquetas", "valor"])
    return {"exito": cargar("probe_success"), "duracion": cargar("probe_duration_seconds"),
            "alertas": cargar("alertas_estado"), "reglas": cargar("reglas_e4")}


def leer_datos_prometheus(url, ini, fin):
    """Pide a Prometheus las mismas muestras crudas (range vectors, de a 6 h)."""
    url = url.rstrip("/")

    def crudo(selector):
        filas, t = [], ini
        while t < fin:
            hasta = min(t + 6 * 3600, fin)
            q = urllib.parse.urlencode({"query": f"{selector}[{int(hasta - t)}s]", "time": hasta})
            with urllib.request.urlopen(f"{url}/api/v1/query?{q}", timeout=120) as r:
                d = json.load(r)
            for s in d["data"]["result"]:
                m = s["metric"]
                etq = ",".join(f'{k}="{v}"' for k, v in sorted(m.items()) if k != "__name__")
                filas += [(float(ts), m.get("__name__", ""), etq, float(v)) for ts, v in s["values"]]
            t = hasta
        return pd.DataFrame(filas, columns=["timestamp", "metrica", "etiquetas", "valor"])
    return {"exito": crudo('probe_success{job="blackbox_https"}'),
            "duracion": crudo('probe_duration_seconds{job="blackbox_https"}'),
            "alertas": crudo("ALERTS"),
            "reglas": crudo('{__name__=~"e4:sli_.+:burnrate6h"}')}


def preparar(datos):
    """Une éxito y duración por timestamp de sondeo y separa el estado de cada alerta."""
    ex = datos["exito"][["timestamp", "valor"]].rename(columns={"valor": "exito"})
    du = datos["duracion"][["timestamp", "valor"]].rename(columns={"valor": "duracion"})
    sondeos = ex.merge(du, on="timestamp", how="outer").sort_values("timestamp").reset_index(drop=True)
    al = datos["alertas"].copy()
    if not al.empty:
        al["alertname"] = al["etiquetas"].str.extract(r'alertname="([^"]+)"')
        al["alertstate"] = al["etiquetas"].str.extract(r'alertstate="([^"]+)"')
    return sondeos, al


# ---------------------------------------------------------------- registros
def leer_episodios(ruta):
    eps = {}
    with open(ruta) as f:
        for fila in csv.DictReader(f):
            inc, rep, ev = fila["incidente"], fila["repeticion"], fila["evento"]
            if inc not in ("I", "II"):
                continue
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
                continue                       # descarta pruebas y la alerta meta
            filas.append({"alerta": n["alerta"], "estado": n["estado"],
                          "recibido": iso_a_epoch(n["recibido"]),
                          "inicio_regla": iso_a_epoch(n.get("inicio_regla")),
                          "fin_regla": iso_a_epoch(n.get("fin_regla"))})
    return pd.DataFrame(filas, columns=["alerta", "estado", "recibido", "inicio_regla", "fin_regla"])


# ---------------------------------------------------------------- cálculos por episodio
def cobertura(sondeos, ini, fin):
    """Porcentaje de sondeos presentes respecto de los esperados en [ini, fin)."""
    n = ((sondeos["timestamp"] >= ini) & (sondeos["timestamp"] < fin)).sum()
    return round(100 * n / ((fin - ini) / PASO), 1)


def malo(fila, sli):
    if pd.isna(fila["exito"]):
        return None
    if sli == "disponibilidad":
        return fila["exito"] == 0
    if pd.isna(fila["duracion"]):
        return None
    return fila["exito"] == 0 or fila["duracion"] >= UMBRAL_LAT    # igual que e4:sli_experiencia:ok


def firing_prometheus(alertas, alerta, t0, fin):
    """Primer instante en que Prometheus registra la alerta en estado firing (serie ALERTS)."""
    if alertas is None or alertas.empty:
        return None
    s = alertas[(alertas["alertname"] == alerta) & (alertas["alertstate"] == "firing") &
                (alertas["timestamp"] >= t0) & (alertas["timestamp"] <= fin)]
    return float(s["timestamp"].min()) if not s.empty else None


def valor_previo(reglas, metrica, t):
    """Último valor de una regla de registro antes de t (None si no hay datos)."""
    if reglas is None or reglas.empty:
        return None
    s = reglas[(reglas["metrica"] == metrica) & (reglas["timestamp"] <= t)]
    return round(float(s.sort_values("timestamp")["valor"].iloc[-1]), 2) if not s.empty else None


def analizar_episodio(e, notif, sondeos, alertas, reglas=None):
    t0, tr = e["t0"], e["t_rest"]
    fin_busqueda = tr + VENTANA_POST_S
    sli = SLI_AFECTADO[e["incidente"]]
    calidad = []

    # sondeos del episodio (timestamps reales)
    dentro = sondeos[(sondeos["timestamp"] > t0) & (sondeos["timestamp"] <= tr)].copy()
    # un sondeo termina en timestamp + duración: el que empezó poco antes de restaurar
    # puede completarse después (p. ej., por la retransmisión del SYN) y es la primera
    # evidencia de recuperación
    sondeos_fin = sondeos["timestamp"] + sondeos["duracion"].fillna(0)
    despues = sondeos[sondeos_fin > tr].copy()
    despues["fin"] = sondeos_fin[sondeos_fin > tr]
    if dentro.empty:
        calidad.append("sin sondeos durante el episodio")
    dentro["malo"] = dentro.apply(lambda f: malo(f, sli), axis=1)
    malos = dentro[dentro["malo"] == True]  # noqa: E712 (None no cuenta como malo)
    primera = float(malos["timestamp"].min()) if not malos.empty else None
    despues["malo"] = despues.apply(lambda f: malo(f, sli), axis=1)
    buenos = despues[despues["malo"] == False]  # noqa: E712
    recuperado = float(buenos["fin"].min()) if not buenos.empty else None
    primera_fin = (primera + float(malos.loc[malos["timestamp"].idxmin(), "duracion"])
                   if primera is not None and pd.notna(malos.loc[malos["timestamp"].idxmin(), "duracion"]) else None)

    # presupuesto consumido: sondeos malos entre la inyección y 2 min después de restaurar
    def consumo(s):
        v = sondeos[(sondeos["timestamp"] > t0) & (sondeos["timestamp"] <= tr + 120)]
        if v.empty:
            return None, None
        m = v.apply(lambda f: malo(f, s), axis=1)
        if m.isna().any():
            calidad.append(f"muestras incompletas para {s}")
        n = int((m == True).sum())  # noqa: E712
        return n, round(n * PASO / PRESUPUESTO_S[s] * 100, 2)
    n_disp, p_disp = consumo("disponibilidad")
    n_exp, p_exp = consumo("experiencia")

    cob_ep = cobertura(sondeos, t0, tr)
    if cob_ep < 95:
        calidad.append(f"cobertura del episodio {cob_ep} %")

    filas = []
    for alerta, (pol, s_al, regla) in ALERTAS.items():
        fila = {"incidente": e["incidente"], "rep": e["rep"], "alerta": alerta, "politica": pol,
                "sli": s_al, "regla": regla, "detectada": "no", "hora_firing": "",
                "t_deteccion_s": None, "t_firing_prometheus_s": None, "t_webhook_s": None,
                "demora_webhook_s": None, "t_apagado_tras_restauracion_s": None,
                "t_apagado_tras_recuperacion_s": None, "nota": ""}
        fp = firing_prometheus(alertas, alerta, t0 - 1, fin_busqueda)
        fila["t_firing_prometheus_s"] = r1(fp - t0) if fp is not None else None
        n = notif[notif["alerta"] == alerta] if not notif.empty else notif
        disp = n[(n["estado"] == "firing") & (n["inicio_regla"] >= t0 - 1) & (n["inicio_regla"] <= fin_busqueda)]
        previas = n[(n["estado"] == "firing") & (n["inicio_regla"] < t0 - 1) & (n["inicio_regla"] > t0 - 6 * 3600)]
        resueltas = n[(n["estado"] == "resolved") & (n["fin_regla"] < t0)]
        previa = previas[~previas["inicio_regla"].round(0).isin(resueltas["inicio_regla"].round(0))]
        if not disp.empty:
            p = disp.sort_values("inicio_regla").iloc[0]
            fila.update(detectada="sí", hora_firing=hora(p["inicio_regla"]),
                        t_deteccion_s=r1(p["inicio_regla"] - t0),
                        t_webhook_s=r1(p["recibido"] - t0),
                        demora_webhook_s=r1(p["recibido"] - p["inicio_regla"]))
            res = n[(n["estado"] == "resolved") & (n["inicio_regla"].round(0) == round(p["inicio_regla"], 0))]
            if not res.empty:
                r = res.iloc[0]
                fin = r["fin_regla"] if pd.notna(r["fin_regla"]) else r["recibido"]
                fila["t_apagado_tras_restauracion_s"] = r1(fin - tr)
                if recuperado is not None:
                    fila["t_apagado_tras_recuperacion_s"] = r1(fin - recuperado)
            else:
                fila["nota"] = "sin notificación de resolución"
        elif not previa.empty:
            fila["nota"] = "activa desde antes del episodio"
        filas.append(fila)

    resumen = {
        "incidente": e["incidente"], "rep": e["rep"],
        "inyeccion": hora(t0), "restauracion": hora(tr), "duracion_falla_s": r1(tr - t0),
        "primera_evidencia_s": r1(primera - t0) if primera is not None else None,
        "hora_primera_evidencia": hora(primera),
        "primera_evidencia_completa_s": r1(primera_fin - t0) if primera_fin is not None else None,
        "recuperacion_servicio_s": r1(recuperado - tr) if recuperado is not None else None,
        "sondeos_en_episodio": len(dentro), "cobertura_episodio_%": cob_ep,
        "cobertura_1h_previa_%": cobertura(sondeos, t0 - 3600, t0),
        "cobertura_6h_previa_%": cobertura(sondeos, t0 - 6 * 3600, t0),
        "burnrate6h_disp_al_inyectar": valor_previo(reglas, "e4:sli_disponibilidad:burnrate6h", t0),
        "burnrate6h_exp_al_inyectar": valor_previo(reglas, "e4:sli_experiencia:burnrate6h", t0),
        "historial_previo_h": r1((t0 - sondeos["timestamp"].min()) / 3600) if not sondeos.empty else None,
        "sondeos_fallidos_disp": n_disp, "presupuesto_disp_%": p_disp,
        "sondeos_no_satisf_exp": n_exp, "presupuesto_exp_%": p_exp,
        "duracion_media_sondeo_s": round(dentro["duracion"].mean(), 3) if dentro["duracion"].notna().any() else None,
        "duracion_mediana_sondeo_s": round(dentro["duracion"].median(), 3) if dentro["duracion"].notna().any() else None,
        "rtt_previo_ms": e.get("rtt_previo_ms", ""), "rtt_durante_ms": e.get("rtt_durante_ms", ""),
        "alertas_A": sum(1 for f in filas if f["politica"] == "A" and f["detectada"] == "sí"),
        "alertas_B": sum(1 for f in filas if f["politica"] == "B" and f["detectada"] == "sí"),
        "calidad_datos": "; ".join(dict.fromkeys(calidad)) or "ok",
    }
    serie = sondeos[(sondeos["timestamp"] >= t0 - PASO) & (sondeos["timestamp"] <= tr + 60)]
    return filas, resumen, serie


def primera_alerta_sli(df):
    """Por episodio y política: primera alerta del SLI afectado (cualquier regla)."""
    filas = []
    for (inc, rep), g in df.groupby(["incidente", "rep"]):
        for pol in ("A", "B"):
            sub = g[(g["politica"] == pol) & (g["sli"] == SLI_AFECTADO[inc]) & (g["detectada"] == "sí")]
            fila = {"incidente": inc, "rep": rep, "politica": pol, "sli_afectado": SLI_AFECTADO[inc],
                    "primera_alerta": "", "regla": "", "t_deteccion_s": None}
            if not sub.empty:
                p = sub.sort_values("t_deteccion_s").iloc[0]
                fila.update(primera_alerta=p["alerta"], regla=p["regla"], t_deteccion_s=p["t_deteccion_s"])
            filas.append(fila)
    return pd.DataFrame(filas)


def huecos(sondeos):
    """Períodos de más de HUECO_S segundos sin sondeos registrados."""
    t = sondeos["timestamp"].sort_values().reset_index(drop=True)
    d = t.diff()
    filas = [{"desde": datetime.fromtimestamp(t[i - 1], TZ).isoformat(timespec="seconds"),
              "hasta": datetime.fromtimestamp(t[i], TZ).isoformat(timespec="seconds"),
              "duracion_min": round(d[i] / 60, 1)} for i in d[d > HUECO_S].index]
    return pd.DataFrame(filas, columns=["desde", "hasta", "duracion_min"])


# ---------------------------------------------------------------- gráficos
def grafico_deteccion(df, out):
    for inc, titulo in (("I", "Incidente I: indisponibilidad"), ("II", "Incidente II: latencia")):
        sub = df[df["incidente"] == inc]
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
        col = "exito" if inc == "I" else "duracion"
        for ax, e in zip(axs[:, 0], lista):
            s = series[(inc, e["rep"])]
            if not s.empty:
                ax.plot((s["timestamp"] - e["t0"]) / 60, s[col], color="black", lw=1, marker=".", ms=2)
            ax.axvspan(0, (e["t_rest"] - e["t0"]) / 60, color="orange", alpha=0.15)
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


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inyecciones", required=True)
    ap.add_argument("--notificaciones", default="/var/log/e4/notificaciones.jsonl")
    fuente = ap.add_mutually_exclusive_group(required=True)
    fuente.add_argument("--datos", help="carpeta generada por exportar_prometheus.py")
    fuente.add_argument("--prom", help="URL de Prometheus, p. ej. http://localhost:9090")
    ap.add_argument("--out", default="results")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    eps = leer_episodios(a.inyecciones)
    notif = leer_notificaciones(a.notificaciones)
    if a.datos:
        datos = leer_datos_exportados(a.datos)
    else:
        ini = min(e["t0"] for e in eps) - 7 * 3600
        fin = max(e["t_rest"] for e in eps) + VENTANA_POST_S
        datos = leer_datos_prometheus(a.prom, ini, fin)
    sondeos, alertas = preparar(datos)
    print(f"Episodios: {len(eps)} | notificaciones A/B: {len(notif)} | sondeos: {len(sondeos)}")

    filas, resumenes, series = [], [], {}
    for e in eps:
        f, r, s = analizar_episodio(e, notif, sondeos, alertas, datos.get("reglas"))
        filas += f
        resumenes.append(r)
        series[(e["incidente"], e["rep"])] = s

    df = pd.DataFrame(filas)
    rs = pd.DataFrame(resumenes)
    pa = primera_alerta_sli(df)
    hu = huecos(sondeos)
    df.to_csv(os.path.join(a.out, "alertas_por_episodio.csv"), index=False)
    rs.to_csv(os.path.join(a.out, "resumen_episodios.csv"), index=False)
    pa.to_csv(os.path.join(a.out, "primera_alerta_sli_afectado.csv"), index=False)
    hu.to_csv(os.path.join(a.out, "huecos_de_datos.csv"), index=False)

    det = df[df["detectada"] == "sí"]
    agg = (df.groupby(["incidente", "alerta", "politica", "regla"])
             .agg(episodios=("rep", "count"), detectados=("detectada", lambda x: (x == "sí").sum()))
             .reset_index())
    if not det.empty:
        tiempos = (det.groupby(["incidente", "alerta"])
                      .agg(deteccion_media_s=("t_deteccion_s", "mean"),
                           deteccion_min_s=("t_deteccion_s", "min"),
                           deteccion_max_s=("t_deteccion_s", "max"),
                           demora_webhook_media_s=("demora_webhook_s", "mean"),
                           apagado_tras_restauracion_medio_s=("t_apagado_tras_restauracion_s", "mean"),
                           apagado_tras_recuperacion_medio_s=("t_apagado_tras_recuperacion_s", "mean"))
                      .round(1).reset_index())
        agg = agg.merge(tiempos, on=["incidente", "alerta"], how="left")
    agg.to_csv(os.path.join(a.out, "resumen_por_alerta.csv"), index=False)

    grafico_deteccion(df, a.out)
    grafico_episodios(eps, series, df, a.out)

    pd.set_option("display.width", 250, "display.max_columns", 30)
    print("\n== Resumen por episodio ==\n", rs.to_string(index=False))
    print("\n== Primera alerta del SLI afectado ==\n", pa.to_string(index=False))
    print("\n== Resumen por alerta ==\n", agg.to_string(index=False))
    print("\n== Huecos de datos ==\n", hu.to_string(index=False) if not hu.empty else "ninguno")
    print(f"\nArchivos generados en {a.out}/")


if __name__ == "__main__":
    main()
