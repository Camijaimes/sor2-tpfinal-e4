# Post-mortem – Incidente I: indisponibilidad del servicio HTTPS
## Resumen
El 27/11/2026, entre las 19:08:28 y las 19:18:28 (episodio I.1, representativo de los tres), el servicio HTTPS de e4-web dejó de responder a los sondeos durante 10 minutos. La falla fue inducida de forma controlada como parte del experimento. Formato sin culpables: el objetivo es aprender del comportamiento del sistema de alertas.

## Impacto
40 sondeos fallidos consecutivos (unos 10 minutos de indisponibilidad), que consumieron el 4,96 % del presupuesto mensual de disponibilidad (201,6 min) y el 2,48 % del de experiencia. En los episodios I.2 e I.3 el impacto fue equivalente (39 sondeos, 4,84 %).

## Línea de tiempo (episodio I.1)
| Hora | Evento |
|---|---|
| 19:08:28 | Inyección: regla iptables que descarta el tráfico TCP/443 proveniente del monitor |
| 19:08:36 | Comienza el primer sondeo afectado; falla a las 19:08:41 al agotar el tiempo límite de 5 s |
| 19:09:38 | A_Indisponibilidad pasa a firing (69,7 s); el webhook la recibe a las 19:09:50 |
| 19:12:54 | B_Disponibilidad_Rapida pasa a firing (266,1 s); notificación a las 19:13:07 |
| 19:16:39 | B_Experiencia_Rapida pasa a firing (491,1 s); notificación a las 19:16:53 |
| 19:18:28 | Restauración: se elimina la regla iptables |
| 19:18:36 | Primer sondeo correcto: el servicio vuelve a responder (8,1 s después de restaurar) |
| 19:18:38 | A_Indisponibilidad resuelta (9,6 s después de restaurar) |
| 19:23:24 – 19:23:39 | Se resuelven las dos alertas de la política B (unos 5 min después de restaurar) |

## Causa
Descarte de paquetes en la cadena INPUT de netfilter de la VM1. El monitor enviaba la solicitud de conexión TCP y no recibía respuesta, por lo que cada sondeo agotaba su tiempo límite. Apache siguió funcionando durante todo el episodio.

## Detección
La política A detectó primero en los tres episodios (69,7 a 75,6 s). La regla rápida de B lo hizo a los 266 a 272 s, después de acumular unos 4 minutos de errores en su ventana de 1 h, tal como predice la teoría. La regla lenta de disponibilidad no se disparó en I.1, pero sí en I.2 e I.3 (77 s), porque su ventana de 6 h todavía contenía el episodio anterior. La política B generó también alertas de experiencia, porque un sondeo fallido no es satisfactorio para ese indicador.

## Qué funcionó
Las dos políticas detectaron todos los episodios; las notificaciones llegaron al receptor unos 12 a 13 s después de cada activación y a Telegram entre 0 y 2 s más tarde (según el historial exportado del chat); el script restauró la red exactamente a los 10 minutos.

## Qué no funcionó o puede mejorar
La política B generó entre dos y cuatro alertas por la misma caída, con información redundante, y las reglas lentas permanecieron activas unos 29 minutos después de resuelto el problema.

## Acciones propuestas
1. Agregar una regla de inhibición que silencie las alertas de experiencia mientras haya una de disponibilidad activa.
2. Usar el umbral fijo como aviso urgente ante caídas totales.
3. Documentar para el equipo de guardia que las reglas lentas pueden seguir activas después de la recuperación.
