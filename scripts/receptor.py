#!/usr/bin/env python3
# Receptor de notificaciones de Alertmanager.
# Por cada alerta recibida, anota una linea JSON con la hora de recepcion.
import json, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

LOG = "/var/log/e4/notificaciones.jsonl"

class Receptor(BaseHTTPRequestHandler):
    def do_POST(self):
        largo = int(self.headers.get("Content-Length", 0))
        cuerpo = json.loads(self.rfile.read(largo) or b"{}")
        recibido = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
        with open(LOG, "a") as f:
            for a in cuerpo.get("alerts", []):
                f.write(json.dumps({
                    "recibido": recibido,
                    "estado": a.get("status"),
                    "alerta": a.get("labels", {}).get("alertname"),
                    "politica": a.get("labels", {}).get("policy"),
                    "sli": a.get("labels", {}).get("sli"),
                    "inicio_regla": a.get("startsAt"),
                    "fin_regla": a.get("endsAt"),
                }) + "\n")
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass

HTTPServer(("127.0.0.1", 5001), Receptor).serve_forever()
