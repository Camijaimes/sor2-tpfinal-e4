#!/usr/bin/env bash
# =====================================================================
# TP Final SOR2 - E4
#
# Incidente I  (indisponibilidad): iptables DROP del tráfico HTTPS que llega
#                                  desde el monitor (VM2) -> el sondeo da timeout.
# Incidente II (latencia):         tc netem agrega retardo a todo lo que sale
#                                  por enp0s8 -> el sondeo responde con lentitud.
#
# Cada incidente se repite REPS veces: inyectar -> esperar DUR -> restaurar ->
# esperar REC (recuperación) antes del siguiente.
# Cada evento queda en LOG con la hora exacta (epoch con nanosegundos + ISO).
#
# Uso:
# sudo systemd-run --unit=e4-experimento /opt/e4/experimento.sh
# Seguimiento:  journalctl -u e4-experimento -f      Log: /var/log/e4/inyecciones.csv
# Para abortar: sudo systemctl stop e4-experimento  
# =====================================================================
set -u

IFACE="enp0s8"              # placa de la red solo-anfitrión (por donde pasa el sondeo)
MONITOR="192.168.56.20"     # IP de la VM2 (origen de los sondeos)
DELAY="600ms"               # retardo del incidente II
DUR=${DUR:-600}             # duración de cada incidente en segundos (10 min)
REC=${REC:-2400}            # recuperación entre episodios en segundos (40 min)
REPS=${REPS:-3}             # repeticiones por incidente
INCIDENTES=${INCIDENTES:-"I II"}
LOG="/var/log/e4/inyecciones.csv"

mkdir -p "$(dirname "$LOG")"
[ -s "$LOG" ] || echo "epoch,iso,incidente,repeticion,evento,detalle" > "$LOG"

registrar() {   # registrar el incidente, la repeticion, el evento y el detalle
    echo "$(date +%s.%N),$(date -Iseconds),$1,$2,$3,${4:-}" >> "$LOG"
    echo "[$(date +%T)] incidente=$1 rep=$2 evento=$3 ${4:-}"
}

limpiar() {     # deja la red como estaba, pase lo que pase
    while iptables -D INPUT -p tcp -s "$MONITOR" --dport 443 -j DROP 2>/dev/null; do :; done
    tc qdisc del dev "$IFACE" root 2>/dev/null || true
}
trap 'limpiar; registrar - - abortado "limpieza por salida inesperada"; exit 1' INT TERM

rtt_promedio() {  # RTT medio (ms) de 5 pings al monitor
    ping -c 5 -q "$MONITOR" | awk -F'/' '/rtt/ {print $5}'
}

limpiar
registrar - - inicio_campana "DUR=${DUR}s REC=${REC}s REPS=${REPS}"

for inc in $INCIDENTES; do
  for rep in $(seq "${REP_INI:-1}" "$REPS"); do
    if [ "$inc" = "I" ]; then
        iptables -I INPUT -p tcp -s "$MONITOR" --dport 443 -j DROP
        registrar I "$rep" inyeccion "iptables DROP tcp/443 desde $MONITOR"
        sleep "$DUR"
        limpiar
        registrar I "$rep" restauracion "regla iptables eliminada"
    else
        base=$(rtt_promedio)
        tc qdisc add dev "$IFACE" root netem delay "$DELAY"
        registrar II "$rep" inyeccion "netem delay $DELAY en $IFACE (RTT previo ${base} ms)"
        sleep 20
        registrar II "$rep" rtt_durante "RTT con netem $(rtt_promedio) ms"
        sleep $((DUR - 20))
        limpiar
        registrar II "$rep" restauracion "qdisc netem eliminada"
    fi
    registrar "$inc" "$rep" inicio_recuperacion "espera ${REC}s"
    sleep "$REC"
  done
done

registrar - - fin_campana ""
