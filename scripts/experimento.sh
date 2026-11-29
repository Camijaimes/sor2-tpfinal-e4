#!/usr/bin/env bash
# =====================================================================
# TP Final SOR2 - E4
#
# Incidente I  (indisponibilidad): iptables DROP del tráfico HTTPS que llega
#                                  desde el monitor (VM2) -> el sondeo da timeout.
# Incidente II (latencia):         tc netem agrega retardo a todo lo que sale
#                                  por enp0s8 -> el sondeo responde con lentitud.
#
# Cada incidente se repite REPS veces: inyectar -> verificar -> esperar hasta
# completar DUR -> restaurar -> verificar -> esperar REC antes del siguiente.
# Cada evento queda en LOG con la hora exacta (epoch con nanosegundos + ISO).
#
# Controles: antes de empezar se comprueban permisos, comandos e interfaz; después
# de cada inyección y de cada restauración se verifica el estado real de iptables y
# de la disciplina de cola. Si algo falla, se registra el error, se limpia la red y
# la campaña se detiene.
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
REC=${REC:-3900}            # recuperación entre episodios en segundos (65 min)
REPS=${REPS:-3}             # repeticiones por incidente
INCIDENTES=${INCIDENTES:-"I II"}
LOG="/var/log/e4/inyecciones.csv"
REGLA=(INPUT -p tcp -s "$MONITOR" --dport 443 -j DROP)

mkdir -p "$(dirname "$LOG")"
[ -s "$LOG" ] || echo "epoch,iso,incidente,repeticion,evento,detalle" > "$LOG"

registrar() {   # incidente, repetición, evento, detalle
    echo "$(date +%s.%N),$(date -Iseconds),$1,$2,$3,${4:-}" >> "$LOG"
    echo "[$(date +%T)] incidente=$1 rep=$2 evento=$3 ${4:-}"
}

limpiar() {     # deja la red como estaba, pase lo que pase
    while iptables -D "${REGLA[@]}" 2>/dev/null; do :; done
    tc qdisc del dev "$IFACE" root 2>/dev/null || true
}

hay_regla()  { iptables -C "${REGLA[@]}" 2>/dev/null; }
hay_netem()  { tc qdisc show dev "$IFACE" | grep -q "netem.*delay"; }

fallar() {      # registra el error, limpia y termina
    registrar "$1" "$2" error "$3"
    limpiar
    if hay_regla || hay_netem; then
        registrar "$1" "$2" error "la limpieza no pudo dejar la red en estado normal"
    fi
    exit 1
}
trap 'limpiar; registrar - - abortado "limpieza por salida inesperada"; exit 1' INT TERM

rtt() {         # RTT de 5 pings al monitor: "promedio (valores individuales)" en ms
    local valores
    valores=$(ping -c 5 -n "$MONITOR" 2>/dev/null | sed -n 's/.*time=\([0-9.]*\).*/\1/p' | paste -sd' ')
    if [ -z "$valores" ]; then echo "sin respuesta"; return; fi
    echo "$valores" | awk '{s=0; for(i=1;i<=NF;i++) s+=$i; printf "%.3f (%s)", s/NF, $0}'
}

esperar_hasta() {   # duerme hasta el epoch indicado (para que DUR no dependa del ping)
    local resto
    resto=$(awk -v f="$1" -v a="$(date +%s.%N)" 'BEGIN{r=f-a; print (r>0)?r:0}')
    sleep "$resto"
}

# ---- controles previos
[ "$(id -u)" -eq 0 ]              || { echo "Debe ejecutarse como root"; exit 1; }
for c in iptables tc ping awk; do
    command -v "$c" >/dev/null    || { echo "Falta el comando $c"; exit 1; }
done
ip link show "$IFACE" >/dev/null 2>&1 || { echo "No existe la interfaz $IFACE"; exit 1; }

limpiar
if hay_regla || hay_netem; then
    registrar - - error "estado inicial con fallas activas que no se pudieron limpiar"; exit 1
fi
registrar - - inicio_campana "DUR=${DUR}s REC=${REC}s REPS=${REPS}"

for inc in $INCIDENTES; do
  for rep in $(seq "${REP_INI:-1}" "$REPS"); do
    if [ "$inc" = "I" ]; then
        iptables -I "${REGLA[@]}"       || fallar I "$rep" "iptables -I devolvió error"
        t0=$(date +%s.%N)
        registrar I "$rep" inyeccion "iptables DROP tcp/443 desde $MONITOR"
        hay_regla                       || fallar I "$rep" "la regla DROP no figura en INPUT"
        registrar I "$rep" verificacion_inyeccion "regla presente en INPUT"
        esperar_hasta "$(awk -v t="$t0" -v d="$DUR" 'BEGIN{printf "%.3f", t+d}')"
        limpiar
        registrar I "$rep" restauracion "regla iptables eliminada"
        hay_regla                       && fallar I "$rep" "la regla DROP sigue presente"
        registrar I "$rep" verificacion_restauracion "regla ausente"
    else
        base=$(rtt)
        tc qdisc add dev "$IFACE" root netem delay "$DELAY" || fallar II "$rep" "tc qdisc add devolvió error"
        t0=$(date +%s.%N)
        registrar II "$rep" inyeccion "netem delay $DELAY en $IFACE (RTT previo ${base} ms)"
        hay_netem                       || fallar II "$rep" "netem no figura en la interfaz"
        registrar II "$rep" verificacion_inyeccion "$(tc qdisc show dev "$IFACE" | head -1)"
        sleep 20
        registrar II "$rep" rtt_durante "RTT con netem $(rtt) ms"
        esperar_hasta "$(awk -v t="$t0" -v d="$DUR" 'BEGIN{printf "%.3f", t+d}')"
        limpiar
        registrar II "$rep" restauracion "qdisc netem eliminada"
        hay_netem                       && fallar II "$rep" "netem sigue presente"
        registrar II "$rep" verificacion_restauracion "RTT posterior $(rtt) ms"
    fi
    registrar "$inc" "$rep" inicio_recuperacion "espera ${REC}s"
    sleep "$REC"
  done
done

registrar - - fin_campana ""
