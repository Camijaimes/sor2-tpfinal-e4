# TP Final SOR2 – E4: SLO, presupuesto de errores y alertas

## De qué se trata
Comparé dos formas de alertar sobre un servicio web Apache con HTTPS:
- **Política A (umbral fijo):** avisa si la falla dura 60 segundos seguidos.
- **Política B (burn rate):** avisa si el presupuesto de errores se gasta demasiado rápido
  (ventanas de 1 h + 5 min y de 6 h + 30 min).

Provoqué 3 caídas de red (iptables) y 3 degradaciones de latencia (tc netem) de 10 minutos
y medí cuál detecta antes, cuántas alertas genera y cuánto presupuesto se consume.

## Laboratorio
| VM | Rol | IP |
|---|---|---|
| e4-web | Apache2 con HTTPS (TLS 1.3) e inyección de fallas | 192.168.56.10 |
| e4-mon | Prometheus, blackbox_exporter, Alertmanager, Grafana y receptor | 192.168.56.20 |


## Estructura
- `configs/` – configuración de cada VM (Prometheus, reglas, Alertmanager, Apache).
- `dashboards/` – dashboard de Grafana en JSON.
- `scripts/` – `experimento.sh` (inyección de fallas), `receptor.py` (registro de notificaciones)
  y `analisis.py` (cálculo de resultados y gráficos).
- `results/` – registros de la campaña, tablas CSV y gráficos.
- `postmortems/` – post-mortem de cada tipo de incidente.
- `informe/` – informe final en PDF.

## Cómo reproducir el análisis (sin las VMs)
Los datos originales de Prometheus están exportados en `results/prometheus/` (muestras crudas
con su timestamp real), así que el análisis se puede repetir sin la instancia de monitoreo:

```bash
pip install pandas matplotlib
python3 scripts/analisis.py --inyecciones results/inyecciones.csv \
    --notificaciones results/notificaciones.jsonl \
    --datos results/prometheus --out results
```
| Archivo en `results/prometheus/` | Contenido |
|---|---|
| `probe_success.csv.gz`, `probe_duration_seconds.csv.gz` | Resultado y duración de cada sondeo |
| `reglas_e4.csv.gz` | Las 18 reglas de registro (SLI, tasas de error y burn rate) |
| `alertas_estado.csv.gz` | Serie `ALERTS`: estado pending/firing de cada alerta |
| `up_blackbox.csv.gz` | Disponibilidad del exportador |
| `metadatos.json`, `reglas_cargadas.json` | Versión, primer dato disponible y reglas cargadas |

`results/telegram_vs_webhook.csv` compara la hora de cada notificación en el webhook y en el
historial exportado del chat de Telegram (resolución de 1 s).

Los datos se exportaron con `scripts/exportar_prometheus.py`. Prometheus tiene datos desde el
26/11/2026 19:46; hubo un único hueco (26/11 21:41–22:57, suspensión del anfitrión) y las
ventanas de 1 h y 6 h previas al primer episodio estaban completas.

## Cómo reproducir el laboratorio
1. Instalar Apache con HTTPS en la VM web y Prometheus, blackbox_exporter, Alertmanager y Grafana
   en la VM de monitoreo usando los archivos de `configs/`.
2. En la VM web, lanzar la campaña: `sudo systemd-run --unit=e4-campana /opt/e4/experimento.sh`
   (parámetros: `DUR`, `REC`, `REPS`, `INCIDENTES`). El script verifica cada inyección y cada
   restauración y se detiene si alguna falla. La campaña registrada en `results/` se hizo con la
   versión anterior, sin estos controles.
3. En la VM de monitoreo, analizar consultando a Prometheus directamente:
   `python3 analisis.py --inyecciones inyecciones.csv --notificaciones /var/log/e4/notificaciones.jsonl --prom http://localhost:9090 --out results`

## Resultados principales
| | Política A | Política B: primera alerta del SLI | Política B: regla rápida |
|---|---|---|---|
| Detección en caídas | 70–76 s | 266 s (I.1) · 77 s (I.2, I.3, por memoria de 6 h) | 266–272 s |
| Detección en latencia | 69–74 s | 115–120 s (regla lenta, por memoria de 6 h) | 505–510 s |
| Alertas por episodio | 1 (de 2 reglas) | 2 a 4 (de 4 reglas) | – |
| Apagado tras restaurar | 4–5 s | ~5 min (rápida) / ~29 min (lenta) | – |

La diferencia en la cantidad de alertas también depende de que B tiene el doble de reglas y de
que su SLI de experiencia cuenta los sondeos fallidos, mientras que la alerta de latencia de A
exige que el sondeo haya sido exitoso.
