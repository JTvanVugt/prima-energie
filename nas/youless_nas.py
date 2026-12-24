"""
Leest het uurverbruik en de meterstand uit de YouLess LS120 en zet ze in een privé GitHub-repository.
De energiepagina haalt het daar elk uur op (GitHub Actions, om 20 over het uur). Bedoeld om elk uur te draaien op de
Synology NAS (DSM Taakplanner). Alleen Python-standaardbibliotheek, werkt vanaf Python 3.8.

Gebruik:
  python3 youless_nas.py           ophalen en (als er iets nieuws is) naar GitHub sturen
  python3 youless_nas.py --test    alleen de YouLess uitlezen en tonen wat er binnenkomt
  python3 youless_nas.py --droog   wel ophalen en opslaan, maar niets naar GitHub sturen

Instellingen staan in youless.ini naast dit script (zie youless.voorbeeld.ini).
Op de NAS blijft het volledige archief bewaard in uren.json; de YouLess zelf houdt
het uurlog maar ongeveer 70 dagen vast.
"""
import argparse
import base64
import calendar
import configparser
import datetime as dt
import hashlib
import http.cookiejar
import json
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "youless.ini"
STORE = HERE / "uren.json"      # {"wh": {"<unix utc>": Wh}, "standen": {"<unix utc>": kWh}, "uploaded": {"YYYY-MM": sha256}, "sha": {...}}
LOG = HERE / "youless.log"
DRY_OUT = HERE / "uitvoer"
UA = "prima-energie-youless/1.0"
MAX_PAGES = 120                 # veiligheidsgrens; de YouLess antwoordt 404 na de laatste pagina
MAX_WH = 20000                  # meer dan 20 kWh in een uur is onmogelijk (bijv. sprong bij instellen meterstand)


# ---------------------------------------------------------------- logboek
def log(msg):
    line = "{:%Y-%m-%d %H:%M:%S}  {}".format(dt.datetime.now(), msg)
    print(msg)
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-500:] if LOG.exists() else []
        lines.append(line)
        LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------- tijd (YouLess logt in CET/CEST)
def _last_sunday_utc(year, month):
    last = calendar.monthrange(year, month)[1]
    d = dt.date(year, month, last)
    d -= dt.timedelta(days=(d.weekday() + 1) % 7)            # terug naar zondag
    return calendar.timegm((d.year, d.month, d.day, 1, 0, 0))  # wissel om 01:00 UTC


def cet_offset(utc_ts):
    y = time.gmtime(utc_ts).tm_year
    return 7200 if _last_sunday_utc(y, 3) <= utc_ts < _last_sunday_utc(y, 10) else 3600


def naive_seconds(iso):
    """'2027-03-14T00:00:00' -> seconden alsof het UTC is (kloktijd zonder tijdzone)."""
    return calendar.timegm(dt.datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").timetuple())


def local_to_utc(naive):
    """Nederlandse kloktijd (naive seconden) -> unix-tijd UTC."""
    for off in (7200, 3600):
        if cet_offset(naive - off) == off:
            return naive - off
    return naive - 3600


# ---------------------------------------------------------------- YouLess
class NotFound(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None                                     # de 302 na het inloggen zelf afhandelen


class YouLess:
    def __init__(self, host, password=""):
        self.base = "http://" + host.strip().rstrip("/")
        self.password = password
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), _NoRedirect(),
            urllib.request.ProxyHandler({}))           # thuisnetwerk: nooit via een (NAS-)proxy

    def _get(self, path):
        req = urllib.request.Request(self.base + path, headers={"User-Agent": UA})
        for attempt in (1, 2):
            try:
                return self.opener.open(req, timeout=20).read()
            except urllib.error.HTTPError:
                raise
            except (socket.timeout, urllib.error.URLError, OSError) as e:
                if attempt == 2:
                    raise OSError("{}{} gaf geen antwoord: {}".format(self.base, path, getattr(e, "reason", e)))
                time.sleep(5)

    def login(self):
        if not self.password:
            return
        try:
            self._get("/L?w=" + urllib.request.quote(self.password))
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303):                # gelukt: sessiecookie 'tk' is opgeslagen
                return
            if e.code == 403:
                raise SystemExit("Inloggen op de YouLess geweigerd: klopt het wachtwoord in youless.ini? "
                                 "(of te snel na een vorige poging; probeer het over een minuut opnieuw)")
            raise

    def json(self, path, retry=True):
        try:
            raw = self._get(path)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(path)
            if e.code == 403 and retry and self.password:  # sessie verlopen
                self.login()
                return self.json(path, retry=False)
            if e.code == 403:
                raise SystemExit("De YouLess vraagt een wachtwoord: vul het in bij [youless] in youless.ini.")
            raise
        return json.loads(raw.decode("utf-8", "replace"))

    def hour_page(self, n):
        """Eén pagina (dag) uit het uurlog: lijst van (unix utc, Wh)."""
        d = self.json("/V?d={}".format(n))
        # Uurvakken volgen de kloktijd van de YouLess (CET/CEST); elk vak apart omrekenen naar UTC.
        # Nog te controleren bij de zomertijdwissel (28 maart 2027): hoe logt de YouLess een dag van 23/25 uur?
        n0, step = naive_seconds(d["tm"]), int(d.get("dt") or 3600)
        t0 = local_to_utc(n0)
        out = []
        for i, v in enumerate(d.get("val") or []):
            if v is None:
                break                                   # einde van de lijst
            s = str(v).strip().replace(",", ".")
            if not s or s == "*":
                continue                                # niet beschikbaar
            try:
                wh = float(s)
            except ValueError:
                continue
            if wh < 0 or wh > MAX_WH:
                continue                                # onmogelijke waarde overslaan
            out.append((local_to_utc(n0 + i * step), wh))
        return t0, out

    def reading(self):
        """Huidige meterstand: (unix utc, kWh)."""
        e = self.json("/e")
        e = e[0] if isinstance(e, list) else e
        kwh = float(str(e["net"]).strip().replace(",", "."))
        now = int(time.time())
        ts = int(e.get("tm") or 0)
        return (ts if abs(now - ts) < 600 else now), round(kwh, 3)  # klok van de YouLess loopt niet goed: eigen tijd


# ---------------------------------------------------------------- opslag
def load_store():
    if STORE.exists():
        try:
            return json.loads(STORE.read_text(encoding="utf-8"))
        except ValueError:
            log("Waarschuwing: uren.json is beschadigd; er wordt opnieuw begonnen.")
    return {"wh": {}, "uploaded": {}, "sha": {}}


def save_store(store):
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    tmp.replace(STORE)


def collect(yl, store, since=0):
    """Haalt pagina's op tot er een volle dag overlap is met wat al bewaard is.
    Uren vóór 'since' (unix utc) worden genegeerd: daar logde de YouLess nullen omdat hij nog niet mat."""
    known = [int(k) for k in store["wh"]]
    last = max(known) if known else None
    new = changed = 0
    pages = 0
    for n in range(1, MAX_PAGES + 1):
        try:
            t0, values = yl.hour_page(n)
        except NotFound:
            break
        pages += 1
        for ts, wh in values:
            if ts < since:
                continue
            key = str(ts)
            old = store["wh"].get(key)
            if old is None:
                new += 1
            elif old != wh:
                changed += 1
            store["wh"][key] = wh
        if last is not None and n >= 2 and t0 <= last - 86400:
            break                                       # ruim overlap met het archief
    return pages, new, changed


def month_files(store):
    """Groepeert per maand (UTC) tot {'YYYY-MM': json-tekst}: uurverbruik in Wh en meterstanden in kWh."""
    months = {}
    for name, values in (("uren", store["wh"]), ("standen", store.get("standen", {}))):
        for k, v in values.items():
            m = time.strftime("%Y-%m", time.gmtime(int(k)))
            months.setdefault(m, {}).setdefault(name, {})[k] = v
    out = {}
    for m, d in months.items():
        body = {"eenheid": "Wh", "uren": dict(sorted(d.get("uren", {}).items()))}
        if d.get("standen"):
            body["standen"] = dict(sorted(d["standen"].items()))
        out[m] = json.dumps(body, separators=(",", ":"))
    return out


# ---------------------------------------------------------------- GitHub
class GitHub:
    def __init__(self, token):
        self.token = token

    def call(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request("https://api.github.com" + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token, "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": UA, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return r.status, (json.loads(raw.decode("utf-8")) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw.decode("utf-8"))
            except ValueError:
                return e.code, None

    def put_file(self, repo, path, text, sha, message):
        body = {"message": message, "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
        if sha:
            body["sha"] = sha
        code, res = self.call("PUT", "/repos/{}/contents/{}".format(repo, path), body)
        if code in (409, 422):                          # sha onbekend of verouderd: opvragen en opnieuw
            code2, cur = self.call("GET", "/repos/{}/contents/{}".format(repo, path))
            if code2 == 200 and cur and cur.get("sha"):
                body["sha"] = cur["sha"]
                code, res = self.call("PUT", "/repos/{}/contents/{}".format(repo, path), body)
        if code not in (200, 201):
            raise RuntimeError("Uploaden van {} mislukt (HTTP {}): {}".format(
                path, code, (res or {}).get("message", "")))
        return res["content"]["sha"]


# ---------------------------------------------------------------- hoofdprogramma
def read_config():
    if not CONFIG.exists():
        raise SystemExit("youless.ini ontbreekt. Kopieer youless.voorbeeld.ini naar youless.ini en vul het in.")
    cp = configparser.ConfigParser()
    cp.read(str(CONFIG), encoding="utf-8")
    return cp


def main():
    ap = argparse.ArgumentParser(description="YouLess-uurdata naar GitHub")
    ap.add_argument("--test", action="store_true", help="alleen uitlezen en tonen")
    ap.add_argument("--droog", action="store_true", help="niets naar GitHub sturen")
    a = ap.parse_args()

    cp = read_config()
    yl = YouLess(cp.get("youless", "adres"), cp.get("youless", "wachtwoord", fallback=""))
    try:
        yl.login()
        if a.test:
            info = yl.json("/d")
            log("YouLess gevonden: model {}, firmware {}".format(info.get("model"), info.get("fw")))
            e = yl.json("/e")
            e = e[0] if isinstance(e, list) and e else e
            log("Meterstand nu: {} kWh, vermogen {} W (P1: {})".format(
                e.get("net"), e.get("pwr"), "ja" if "p1" in e else "nee"))
            t0, vals = yl.hour_page(1)
            log("Uurlog vandaag: {} uur, begint {} UTC".format(len(vals), time.strftime("%Y-%m-%d %H:%M", time.gmtime(t0))))
            for ts, wh in vals[-3:]:
                log("  {} UTC  {:.0f} Wh".format(time.strftime("%H:%M", time.gmtime(ts)), wh))
            return 0
        store = load_store()
        since = cp.get("youless", "meten_vanaf", fallback="").strip()
        since = local_to_utc(naive_seconds(since + "T00:00:00")) if since else 0
        pages, new, changed = collect(yl, store, since)
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        log("FOUT bij uitlezen YouLess: {}".format(e))
        return 4
    try:                                                # de uurdata gaat door, ook als dit mislukt
        ts, kwh = yl.reading()
        if kwh > 0:
            store.setdefault("standen", {})[str(ts)] = kwh
            log("Meterstand: {} kWh".format(kwh))
    except (NotFound, urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
        log("Waarschuwing: meterstand niet gelezen: {!r}".format(e))
    save_store(store)
    log("YouLess: {} pagina's gelezen, {} nieuwe en {} gewijzigde uren, {} in archief".format(
        pages, new, changed, len(store["wh"])))

    files = month_files(store)
    todo = {m: t for m, t in files.items()
            if store["uploaded"].get(m) != hashlib.sha256(t.encode("utf-8")).hexdigest()}
    if not todo:
        return 0
    if a.droog:
        DRY_OUT.mkdir(exist_ok=True)
        for m, t in todo.items():
            (DRY_OUT / (m + ".json")).write_text(t, encoding="utf-8")
        log("Droog: {} maandbestand(en) in {} gezet, niets verstuurd".format(len(todo), DRY_OUT.name))
        return 0

    gh = GitHub(cp.get("github", "token"))
    data_repo = cp.get("github", "data_repo")
    try:
        for m in sorted(todo):
            sha = gh.put_file(data_repo, "uren/{}.json".format(m), todo[m], store["sha"].get(m),
                              "Uurdata {}".format(m))
            store["sha"][m] = sha
            store["uploaded"][m] = hashlib.sha256(todo[m].encode("utf-8")).hexdigest()
            save_store(store)
        log("GitHub: {} bijgewerkt".format(", ".join(sorted(todo))))
    except (RuntimeError, urllib.error.URLError, OSError) as e:
        log("FOUT bij GitHub: {}".format(e))
        return 5
    return 0


if __name__ == "__main__":
    sys.exit(main())
