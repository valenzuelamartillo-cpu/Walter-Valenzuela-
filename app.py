#!/usr/bin/env python3
"""Escáner Cripto v2 — Servidor web sin dependencias externas (solo Python 3)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import urllib.parse

import journal
import scanner

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", 8080))


def _load_page() -> str:
    with open(os.path.join(BASE_DIR, "index.html"), encoding="utf-8") as f:
        return f.read()


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, obj: dict | list, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        n = min(int(self.headers.get("Content-Length", 0) or 0), 10000)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                body = _load_page().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/ranking":
                cfg = journal.get_settings()
                force = qs.get("force", ["0"])[0] == "1"
                q = qs.get("q", [""])[0].strip().upper()
                tier = qs.get("tier", [""])[0].strip().upper()
                limit = max(1, min(600, int(qs.get("limit", ["150"])[0])))
                rows = scanner.get_ranking(force=force, settings=cfg)
                if q:
                    rows = [r for r in rows if q in r["instId"] or q in r["base"] or q in r["group"].upper()]
                if tier:
                    rows = [r for r in rows if r["liquidity"] == tier]
                self._send_json({
                    "total": len(rows),
                    "items": rows[:limit],
                    "settings": cfg,
                })
                return

            if path == "/api/scan":
                cfg = journal.get_settings()
                force = qs.get("force", ["0"])[0] == "1"
                self._send_json(scanner.run_scan(settings=cfg, force=force, top_n=16))
                return

            if path == "/api/analyze":
                inst_id = qs.get("instId", ["BTC-USDT-SWAP"])[0]
                force = qs.get("force", ["0"])[0] == "1"
                cfg = journal.get_settings()
                self._send_json(scanner.analyze_symbol(inst_id, settings=cfg, force=force))
                return

            if path == "/api/portfolio":
                self._send_json(journal.get_portfolio(include_live=True))
                return

            if path == "/api/health":
                self._send_json({"ok": True})
                return

            self.send_error(404)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json()
            if path == "/api/trade/open":
                res = journal.open_trade(
                    inst_id=str(body.get("instId", "")),
                    direction=str(body.get("direction", "LONG")),
                    note=str(body.get("note", "")),
                )
                self._send_json(res)
                return

            if path == "/api/trade/action":
                cp = body.get("custom_price")
                res = journal.trade_action(
                    trade_id=str(body.get("id", "")),
                    action=str(body.get("action", "")),
                    custom_price=float(cp) if cp not in (None, "") else None,
                )
                self._send_json(res)
                return

            if path == "/api/settings":
                cfg = journal.update_settings(body)
                # Clear cached scan so next fetch reflects updated gates immediately
                with scanner._LOCK:
                    scanner._CACHE["scan_t"] = 0.0
                    scanner._CACHE["analysis"].clear()
                self._send_json({"settings": cfg})
                return

            if path == "/api/portfolio/reset":
                if not body.get("confirm"):
                    self._send_json({"error": "Confirmación requerida"}, 400)
                    return
                self._send_json(journal.reset_portfolio())
                return

            self.send_error(404)
        except ValueError as e:
            self._send_json({"error": str(e)}, 400)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def log_message(self, fmt: str, *args) -> None:
        pass


if __name__ == "__main__":
    print(f"Escáner Cripto v2 listo en http://localhost:{PORT}  (Ctrl+C para salir)")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
