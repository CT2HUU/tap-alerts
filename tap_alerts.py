#!/usr/bin/env python3
"""
tap-alerts: avisa no Telegram quando um avião da TAP Air Portugal (ou de outro
prefixo de callsign configurado) declara emergência ou parece divergir.

Só usa a biblioteca padrão do Python (>= 3.8), para correr num LXC mínimo.

Fontes de dados (gratuitas, uso pessoal/não comercial):
  - ADS-B: airplanes.live (por omissão), adsb.lol ou adsb.fi
  - Rotas (origem/destino por callsign): adsbdb.com
  - Aeroportos (para dizer onde está a descer): OurAirports (domínio público)
"""

import argparse
import csv
import io
import json
import logging
import math
import os
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html import escape

VERSION = "1.0.0"
USER_AGENT = f"tap-alerts/{VERSION} (+https://github.com/CT2HUU/tap-alerts)"

PROVIDERS = {
    # base, caminho por squawk, caminho por matrícula (aceita lista separada por vírgulas)
    "airplanes.live": ("https://api.airplanes.live/v2", "/squawk/{}", "/reg/{}"),
    "adsb.lol": ("https://api.adsb.lol/v2", "/sqk/{}", "/reg/{}"),
    "adsb.fi": ("https://opendata.adsb.fi/api/v2", "/sqk/{}", "/registration/{}"),
}

ADSBDB_CALLSIGN = "https://api.adsbdb.com/v0/callsign/{}"
OURAIRPORTS_CSV = "https://davidmegginson.github.io/ourairports-data/airports.csv"

SQUAWK_MEANING = {
    "7700": "Emergência geral",
    "7600": "Falha de comunicações rádio",
    "7500": "Interferência ilícita (sequestro)",
}
EMERGENCY_MEANING = {
    "general": "Emergência geral",
    "lifeguard": "Prioridade médica (lifeguard)",
    "minfuel": "Combustível mínimo",
    "nordo": "Sem rádio (NORDO)",
    "unlawful": "Interferência ilícita",
    "downed": "Aeronave abatida/acidentada",
    "reserved": "Emergência (reservado)",
}

log = logging.getLogger("tap-alerts")


# --------------------------------------------------------------------------- #
# Configuração
# --------------------------------------------------------------------------- #

def _env(name, default=None):
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else v.strip()


def _env_list(name, default):
    return [x.strip() for x in _env(name, default).split(",") if x.strip()]


class Config:
    def __init__(self):
        self.bot_token = _env("TELEGRAM_BOT_TOKEN")
        self.chat_ids = _env_list("TELEGRAM_CHAT_ID", "")
        self.prefixes = [p.upper() for p in _env_list("CALLSIGN_PREFIXES", "TAP")]
        self.provider = _env("PROVIDER", "airplanes.live")
        self.fallback_provider = _env("FALLBACK_PROVIDER", "adsb.lol")
        self.poll_interval = int(_env("POLL_INTERVAL", "60"))
        self.request_gap = float(_env("REQUEST_GAP", "1.5"))
        self.squawks = _env_list("SQUAWKS", "7700,7600,7500")
        self.emergency_types = _env_list("EMERGENCY_TYPES", "general,minfuel,nordo,unlawful,downed,reserved")
        self.reg_patterns = _env_list("REG_PATTERNS", "CS-T??,CS-DJ?")
        self.reg_chunk = int(_env("REG_CHUNK", "250"))
        self.enable_diversion = _env("ENABLE_DIVERSION", "1") == "1"
        self.div_min_dist_km = float(_env("DIVERSION_MIN_DIST_KM", "60"))
        self.div_max_alt_ft = float(_env("DIVERSION_MAX_ALT_FT", "6000"))
        self.div_turnback_km = float(_env("DIVERSION_TURNBACK_KM", "150"))
        self.route_cache_hours = float(_env("ROUTE_CACHE_HOURS", "12"))
        self.cooldown_hours = float(_env("ALERT_COOLDOWN_HOURS", "6"))
        self.notify_resolved = _env("NOTIFY_RESOLVED", "1") == "1"
        self.data_dir = _env("DATA_DIR", "/var/lib/tap-alerts")
        self.map_url = _env("MAP_URL", "https://globe.airplanes.live/?icao={hex}")

        if self.provider not in PROVIDERS:
            raise SystemExit(f"PROVIDER inválido: {self.provider}. Opções: {', '.join(PROVIDERS)}")
        if self.fallback_provider and self.fallback_provider not in PROVIDERS:
            self.fallback_provider = None
        self.poll_interval = max(self.poll_interval, 30)  # respeitar as APIs gratuitas
        self.request_gap = max(self.request_gap, 1.1)     # limite de 1 pedido/s


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

class Http:
    def __init__(self, gap):
        self.gap = gap
        self._last = {}

    def _throttle(self, host):
        last = self._last.get(host, 0)
        wait = self.gap - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def request(self, url, data=None, timeout=20, raw=False):
        host = urllib.parse.urlsplit(url).netloc
        self._throttle(host)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            content = r.read()
        return content if raw else json.loads(content.decode("utf-8"))


# --------------------------------------------------------------------------- #
# Utilitários
# --------------------------------------------------------------------------- #

def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def expand_patterns(patterns):
    """'CS-T??' -> CS-TAA ... CS-TZZ ('?' = qualquer letra A-Z)."""
    out = []
    for p in patterns:
        acc = [""]
        for ch in p.upper():
            if ch == "?":
                acc = [a + l for a in acc for l in string.ascii_uppercase]
            else:
                acc = [a + ch for a in acc]
        out.extend(acc)
    return sorted(set(out))


def callsign_of(ac):
    return (ac.get("flight") or "").strip().upper()


def alt_ft(ac):
    a = ac.get("alt_baro")
    if a == "ground":
        return 0
    if isinstance(a, (int, float)):
        return a
    a = ac.get("alt_geom")
    return a if isinstance(a, (int, float)) else None


def vrate(ac):
    for k in ("baro_rate", "geom_rate"):
        v = ac.get(k)
        if isinstance(v, (int, float)):
            return v
    return None


def fmt_alt(ac):
    if ac.get("alt_baro") == "ground":
        return "no solo"
    a = alt_ft(ac)
    return f"{int(a):,} ft".replace(",", " ") if a is not None else "?"


# --------------------------------------------------------------------------- #
# Aeroportos (OurAirports) e rotas (adsbdb)
# --------------------------------------------------------------------------- #

class Airports:
    def __init__(self, http, data_dir):
        self.http = http
        self.path = os.path.join(data_dir, "airports.json")
        self.items = []

    def load(self):
        try:
            fresh = os.path.exists(self.path) and time.time() - os.path.getmtime(self.path) < 30 * 86400
            if not fresh:
                self._download()
            with open(self.path, encoding="utf-8") as f:
                self.items = json.load(f)
            log.info("Aeroportos carregados: %d", len(self.items))
        except Exception as e:  # não é crítico
            log.warning("Não foi possível carregar a lista de aeroportos: %s", e)

    def _download(self):
        log.info("A descarregar lista de aeroportos (OurAirports)...")
        raw = self.http.request(OURAIRPORTS_CSV, timeout=120, raw=True).decode("utf-8")
        items = []
        for row in csv.DictReader(io.StringIO(raw)):
            if row.get("type") not in ("large_airport", "medium_airport"):
                continue
            try:
                items.append([
                    row.get("icao_code") or row.get("gps_code") or row["ident"],
                    row.get("iata_code") or "",
                    row["name"],
                    row.get("municipality") or "",
                    float(row["latitude_deg"]),
                    float(row["longitude_deg"]),
                ])
            except (KeyError, ValueError):
                continue
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f)
        os.replace(tmp, self.path)

    def nearest(self, lat, lon):
        best, bd = None, 1e9
        for it in self.items:
            d = haversine_km(lat, lon, it[4], it[5])
            if d < bd:
                best, bd = it, d
        if not best:
            return None
        return {"icao": best[0], "iata": best[1], "name": best[2], "city": best[3], "dist_km": bd}


class Routes:
    def __init__(self, http, cache_hours):
        self.http = http
        self.ttl = cache_hours * 3600
        self.cache = {}

    def get(self, callsign):
        hit = self.cache.get(callsign)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        route = None
        try:
            data = self.http.request(ADSBDB_CALLSIGN.format(urllib.parse.quote(callsign)))
            fr = (data.get("response") or {}).get("flightroute") if isinstance(data, dict) else None
            if isinstance(fr, dict) and fr.get("origin") and fr.get("destination"):
                route = {k: fr[k] for k in ("origin", "destination", "midpoint") if fr.get(k)}
        except urllib.error.HTTPError as e:
            if e.code != 404:
                log.warning("adsbdb %s: HTTP %s", callsign, e.code)
                return None  # não guardar em cache erros temporários
        except Exception as e:
            log.warning("adsbdb %s: %s", callsign, e)
            return None
        self.cache[callsign] = (time.time(), route)
        return route


def apt_label(a):
    if not a:
        return "?"
    code = a.get("iata_code") or a.get("iata") or a.get("icao_code") or a.get("icao") or ""
    city = a.get("municipality") or a.get("city") or a.get("name") or ""
    return f"{city} ({code})" if code else city


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #

def send_telegram(cfg, http, text):
    if not cfg.bot_token or not cfg.chat_ids:
        log.warning("Telegram não configurado; mensagem:\n%s", text)
        return False
    ok = True
    url = f"https://api.telegram.org/bot{cfg.bot_token}/sendMessage"
    for chat in cfg.chat_ids:
        payload = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        for attempt in range(3):
            try:
                http.request(url, data=payload)
                break
            except Exception as e:
                log.warning("Falha ao enviar para Telegram (tentativa %d): %s", attempt + 1, e)
                time.sleep(3 * (attempt + 1))
        else:
            ok = False
    return ok


# --------------------------------------------------------------------------- #
# Monitor
# --------------------------------------------------------------------------- #

class Monitor:
    def __init__(self, cfg, http=None):
        self.cfg = cfg
        self.http = http or Http(cfg.request_gap)
        os.makedirs(cfg.data_dir, exist_ok=True)
        self.state_path = os.path.join(cfg.data_dir, "state.json")
        self.state = self._load_state()
        self.regs = expand_patterns(cfg.reg_patterns)
        self.routes = Routes(self.http, cfg.route_cache_hours)
        self.airports = Airports(self.http, cfg.data_dir)
        self.track = {}  # hex -> info de voo em memória (diversões)

    # ---- estado persistente (evita alertas repetidos após reinício) ----
    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                s = json.load(f)
                s.setdefault("alerts", {})
                s.setdefault("active", {})
                return s
        except Exception:
            return {"alerts": {}, "active": {}}

    def _save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    def _should_alert(self, key):
        last = self.state["alerts"].get(key)
        return not last or time.time() - last > self.cfg.cooldown_hours * 3600

    def _mark(self, key):
        self.state["alerts"][key] = time.time()

    def _prune(self):
        cutoff = time.time() - max(self.cfg.cooldown_hours, 24) * 3600
        self.state["alerts"] = {k: v for k, v in self.state["alerts"].items() if v > cutoff}
        self.state["active"] = {k: v for k, v in self.state["active"].items() if v.get("t", 0) > cutoff}

    # ---- recolha de dados ----
    def _fetch(self, path_tpl, arg):
        providers = [self.cfg.provider] + ([self.cfg.fallback_provider] if self.cfg.fallback_provider
                                           and self.cfg.fallback_provider != self.cfg.provider else [])
        for name in providers:
            base, sqk_path, reg_path = PROVIDERS[name]
            path = {"sqk": sqk_path, "reg": reg_path}[path_tpl]
            url = base + path.format(arg)
            try:
                data = self.http.request(url)
                return data.get("ac") or data.get("aircraft") or []
            except Exception as e:
                log.warning("%s falhou (%s): %s", name, path_tpl, e)
        return None

    def matches(self, ac):
        cs = callsign_of(ac)
        return any(cs.startswith(p) for p in self.cfg.prefixes)

    def collect(self):
        """Devolve {hex: aircraft} com os voos dos prefixos configurados."""
        seen = {}
        # 1) varrimento por squawk de emergência (apanha também aviões fora da lista de matrículas)
        for sq in self.cfg.squawks:
            res = self._fetch("sqk", sq)
            for ac in res or []:
                if self.matches(ac):
                    seen[ac.get("hex")] = ac
        # 2) frota por matrículas (dá emergência por flag ADS-B e dados para divergências)
        for i in range(0, len(self.regs), self.cfg.reg_chunk):
            chunk = ",".join(self.regs[i:i + self.cfg.reg_chunk])
            res = self._fetch("reg", chunk)
            for ac in res or []:
                if self.matches(ac):
                    seen.setdefault(ac.get("hex"), ac)
        return seen

    # ---- deteção ----
    def emergency_reason(self, ac):
        sq = str(ac.get("squawk") or "")
        if sq in self.cfg.squawks:
            return f"Squawk {sq}: {SQUAWK_MEANING.get(sq, 'emergência')}", f"sqk{sq}"
        em = (ac.get("emergency") or "none").lower()
        if em in self.cfg.emergency_types:
            return f"Estado ADS-B: {EMERGENCY_MEANING.get(em, em)}", f"em-{em}"
        return None, None

    def _header(self, ac):
        cs = callsign_of(ac)
        reg = ac.get("r") or "?"
        typ = ac.get("t") or "?"
        return f"<b>{escape(cs)}</b> · {escape(reg)} · {escape(typ)}"

    def _position(self, ac):
        lat, lon = ac.get("lat"), ac.get("lon")
        parts = [f"Altitude: {fmt_alt(ac)}"]
        vr = vrate(ac)
        if vr is not None:
            parts.append(f"Razão vertical: {int(vr)} ft/min")
        if ac.get("gs") is not None:
            parts.append(f"Velocidade: {int(ac['gs'])} kt")
        if lat is not None and lon is not None:
            near = self.airports.nearest(lat, lon)
            if near:
                parts.append(f"Aeroporto mais próximo: {escape(apt_label(near))} a {near['dist_km']:.0f} km")
        return "\n".join(parts)

    def _route_line(self, cs):
        r = self.routes.get(cs)
        if not r:
            return "", r
        line = f"Rota prevista: {escape(apt_label(r['origin']))} → {escape(apt_label(r['destination']))}"
        return line, r

    def _link(self, ac):
        return f'<a href="{escape(self.cfg.map_url.format(hex=ac.get("hex", "")))}">Ver no mapa</a>'

    def check_emergency(self, hx, ac):
        reason, code = self.emergency_reason(ac)
        active = self.state["active"]
        if reason:
            key = f"{hx}:{callsign_of(ac)}:{code}"
            if self._should_alert(key):
                route_line, _ = self._route_line(callsign_of(ac))
                text = "\n".join(filter(None, [
                    f"🚨 <b>EMERGÊNCIA</b> {self._header(ac)}",
                    escape(reason),
                    route_line,
                    self._position(ac),
                    self._link(ac),
                ]))
                if send_telegram(self.cfg, self.http, text):
                    self._mark(key)
                    active[hx] = {"cs": callsign_of(ac), "reason": reason, "ok_count": 0, "t": time.time()}
            elif hx in active:
                active[hx]["ok_count"] = 0
        elif hx in active:
            active[hx]["ok_count"] = active[hx].get("ok_count", 0) + 1
            if active[hx]["ok_count"] >= 2:
                info = active.pop(hx)
                if self.cfg.notify_resolved:
                    send_telegram(self.cfg, self.http,
                                  f"✅ {self._header(ac)}\nDeixou de indicar emergência "
                                  f"(antes: {escape(info['reason'])}).\n{self._link(ac)}")

    def check_diversion(self, hx, ac):
        lat, lon, alt = ac.get("lat"), ac.get("lon"), alt_ft(ac)
        cs = callsign_of(ac)
        if lat is None or lon is None or alt is None or not cs:
            return
        route = self.routes.get(cs)
        if not route:
            return
        o, d = route["origin"], route["destination"]
        try:
            d_orig = haversine_km(lat, lon, o["latitude"], o["longitude"])
            d_dest = haversine_km(lat, lon, d["latitude"], d["longitude"])
            mids = [route["midpoint"]] if route.get("midpoint") else []
            d_mid = min([haversine_km(lat, lon, m["latitude"], m["longitude"]) for m in mids] or [1e9])
        except (KeyError, TypeError):
            return

        t = self.track.get(hx)
        if not t or t["cs"] != cs:
            t = self.track[hx] = {"cs": cs, "max_orig": 0.0, "hits": 0, "last": 0}
        t["max_orig"] = max(t["max_orig"], d_orig)
        t["last"] = time.time()

        vr = vrate(ac)
        on_ground = ac.get("alt_baro") == "ground"
        descending_low = alt <= self.cfg.div_max_alt_ft and (on_ground or (vr is not None and vr < -300) or alt < 2500)
        far_from_dest = d_dest > self.cfg.div_min_dist_km and d_mid > self.cfg.div_min_dist_km

        kind = None
        if descending_low and far_from_dest:
            if d_orig > self.cfg.div_min_dist_km:
                kind = "div"
            elif t["max_orig"] > self.cfg.div_turnback_km:
                kind = "turnback"
        t["hits"] = t["hits"] + 1 if kind else 0
        if not kind or t["hits"] < 2:  # exigir 2 leituras seguidas para reduzir falsos positivos
            return

        key = f"{hx}:{cs}:{kind}"
        if not self._should_alert(key):
            return
        if kind == "div":
            title = "⚠️ <b>POSSÍVEL DIVERGÊNCIA</b>"
            detail = f"Está a {d_dest:.0f} km do destino previsto e a descer/aterrado noutro local."
        else:
            title = "↩️ <b>POSSÍVEL REGRESSO À ORIGEM</b>"
            detail = (f"Chegou a afastar-se {t['max_orig']:.0f} km da origem e está agora a descer "
                      f"perto dela ({d_orig:.0f} km).")
        route_line, _ = self._route_line(cs)
        text = "\n".join(filter(None, [
            f"{title} {self._header(ac)}",
            route_line,
            detail,
            self._position(ac),
            "<i>Rota segundo adsbdb; pode estar desatualizada (falsos positivos possíveis).</i>",
            self._link(ac),
        ]))
        if send_telegram(self.cfg, self.http, text):
            self._mark(key)

    def cycle(self):
        seen = self.collect()
        log.info("Ciclo: %d voos %s visíveis", len(seen), "/".join(self.cfg.prefixes))
        for hx, ac in seen.items():
            try:
                self.check_emergency(hx, ac)
                if self.cfg.enable_diversion:
                    self.check_diversion(hx, ac)
            except Exception:
                log.exception("Erro a processar %s", hx)
        # esquecer voos que deixaram de ser vistos
        now = time.time()
        for hx in list(self.track):
            if now - self.track[hx]["last"] > 3 * 3600:
                del self.track[hx]
        self._prune()
        self._save_state()

    def run(self):
        self.airports.load()
        log.info("A monitorizar prefixos %s via %s (%d matrículas, ciclo de %ds)",
                 self.cfg.prefixes, self.cfg.provider, len(self.regs), self.cfg.poll_interval)
        while True:
            start = time.monotonic()
            try:
                self.cycle()
            except Exception:
                log.exception("Erro no ciclo")
            time.sleep(max(5, self.cfg.poll_interval - (time.monotonic() - start)))


def main():
    ap = argparse.ArgumentParser(description="Alertas de emergência/divergência de voos via Telegram")
    ap.add_argument("--test-telegram", action="store_true", help="envia uma mensagem de teste e sai")
    ap.add_argument("--once", action="store_true", help="executa um só ciclo e sai")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config()
    if args.test_telegram:
        ok = send_telegram(cfg, Http(cfg.request_gap),
                           f"✅ tap-alerts {VERSION}: mensagem de teste. A monitorizar {', '.join(cfg.prefixes)}.")
        sys.exit(0 if ok else 1)
    mon = Monitor(cfg)
    if args.once:
        mon.airports.load()
        mon.cycle()
        return
    mon.run()


if __name__ == "__main__":
    main()
