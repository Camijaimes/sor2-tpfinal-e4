# Post-mortem – Incidente II: degradación de latencia
## Resumen
El 27/11/2026, entre las 22:53:54 y las 23:04:16 (622 s; episodio II.1, representativo de los tres), el servicio siguió respondiendo correctamente, pero con una demora de alrededor de 2 segundos por solicitud, debido a un retardo de 600 ms inyectado en la red. La falla fue inducida de forma controlada.
## Impacto
Ningún sondeo falló (disponibilidad intacta), pero 41 sondeos no fueron satisfactorios por superar los 500 ms, lo que consumió el 2,54 % del presupuesto mensual de experiencia (403,2 min). La duración mediana del sondeo pasó de unos 5 ms a 1,92 s.

## Línea de tiempo (episodio II.1)
| Hora | Evento |
|---|---|
| 22:53:54 | Inyección: netem agrega 600 ms a la cola de salida de enp0s8 en la VM1 (ping previo: 0,285 ms) |
| 22:54:06 | Comienza el primer sondeo con duración mayor a 500 ms |
| 22:54:22 | Ping medido durante la falla: 1437 ms de promedio (5 paquetes) |
| 22:55:08 | A_LatenciaAlta pasa a firing (73,9 s); notificación a las 22:55:20 |
| 22:55:54 | B_Experiencia_Lenta pasa a firing (120,3 s) |
| 23:02:24 | B_Experiencia_Rapida pasa a firing (510,3 s) |
| 23:04:16 | Restauración: se elimina la disciplina de cola netem |
| 23:04:21 | Primer sondeo rápido: el servicio se recupera (5,2 s después de restaurar) |
| 23:04:23 | A_LatenciaAlta resuelta (6,9 s después de restaurar) |
| 23:09:09 | B_Experiencia_Rapida resuelta (293 s después) |
| 23:33:09 | B_Experiencia_Lenta resuelta (1733 s después) |

## Causa
Retardo artificial aplicado por netem a cada paquete que sale de la VM1. Como el retardo actúa en un solo sentido, afectó cada mensaje de respuesta del servidor: la confirmación TCP, el mensaje del handshake TLS 1.3 y la respuesta HTTP. Por eso 600 ms configurados se tradujeron en sondeos de alrededor de 1,9 s, y no de 0,6 s.

## Detección
La política A detectó primero en los tres episodios (68,6 a 73,9 s). La regla rápida de B necesitó unos 505 a 510 s, porque el presupuesto de experiencia (1 %) es el doble que el de disponibilidad. La regla lenta de B se disparó antes que la rápida (115 a 120 s), porque su ventana de 6 h contenía errores de experiencia de los episodios de indisponibilidad previos. Ninguna alerta de disponibilidad se disparó, lo cual es correcto.

## Qué funcionó
Cada indicador respondió solo al tipo de falla que le corresponde; la alerta de latencia de A filtró los picos aislados de la línea de base gracias a su persistencia de 60 s.

## Qué no funcionó o puede mejorar
La regla rápida de B detectó la degradación cuando ya habían transcurrido 8,5 de los 10 minutos. La respuesta de la regla lenta depende de la historia y no del incidente en curso. El RTT promedio medido durante la falla fue de 1437, 744 y 659 ms en los tres episodios. El primero es más del doble de los otros dos; como solo se registró el promedio de cinco paquetes, no es posible determinar la causa de esa diferencia.

## Acciones propuestas
1. Para la latencia, evaluar umbrales de burn rate más agresivos o ventanas más cortas si se busca detección temprana.
2. Medir la latencia con un histograma del lado del servidor, que permita percentiles reales.
3. Registrar el RTT de cada paquete y no solo el promedio (ya incorporado en la versión corregida del script), para poder analizar diferencias como la observada en el primer episodio.
4. Controlar la duración de cada episodio: por el tiempo del ping, los episodios de latencia duraron entre 605 y 622 s en lugar de 600 s (corregido en el script).
