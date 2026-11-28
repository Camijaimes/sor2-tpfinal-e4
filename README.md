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

## Cómo reproducir
1. Instalar Apache con HTTPS en VM con la web y Prometheus, blackbox_exporter, Alertmanager y Grafana
   en VM de monitoreo usando los archivos de `configs/`.
2. En VM con la web, lanzar la campaña: `sudo systemd-run --unit=e4-campana /opt/e4/experimento.sh`
   (parámetros: `DUR`, `REC`, `REPS`, `INCIDENTES`; en la campaña final `REC=3900`).
3. En VM de monitoreo, analizar:
   `python3 analisis.py --inyecciones inyecciones.csv --notificaciones /var/log/e4/notificaciones.jsonl --out results`



## Resultados principales
| | Política A | Política B (regla rápida) |
|---|---|---|
| Detección en caídas | ~74 s | ~270 s |
| Detección en latencia | ~72 s | ~508 s |
| Alertas por episodio | 1 | 2 a 4 |
| Se apaga tras restaurar | segundos | ~5 min (rápida) / ~29 min (lenta) |
