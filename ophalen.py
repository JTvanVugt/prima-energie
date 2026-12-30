"""
Haalt de meetdata op uit het Prima Power-portaal en zet die klaar voor energie-vergelijker.html.

Gebruik:
  python ophalen.py                    ophalen (vraagt de eerste keer om e-mail en wachtwoord)
  python ophalen.py --opnieuw-inloggen andere inloggegevens opgeven
  python ophalen.py --taak-installeren dagelijks automatisch ophalen via Windows Taakplanner
  python ophalen.py --taak-verwijderen de geplande taak weer verwijderen
  python ophalen.py --alleen-datajs    data.js opnieuw maken uit de bestanden in Input/ (zonder internet)
  python ophalen.py --vergeet          inloggegevens uit Windows Referentiebeheer verwijderen
  python ophalen.py --github-geheimen  inloggegevens en paginawachtwoord als geheimen in GitHub zetten
  python ophalen.py --uren MAP         ook de YouLess-uurdata uit MAP/uren/*.json meenemen in data.js

Het wachtwoord wordt bewaard in Windows Referentiebeheer (Credential Manager), niet in een bestand.
Op de laptop wordt alleen de Python-standaardbibliotheek gebruikt.

In de cloud (GitHub Actions) komen de inloggegevens uit de omgevingsvariabelen PRIMA_EMAIL en
PRIMA_WACHTWOORD. Staat PRIMA_PAGINA_WACHTWOORD ingesteld, dan wordt data.js versleuteld
(AES-GCM, sleutel via PBKDF2); daarvoor is het pakket 'cryptography' nodig.
"""
import argparse
import base64
import datetime as dt
import getpass
import hashlib
import http.cookiejar
import json
import os
import zlib
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://prima-power.nl"
PARAMS = {  # parameter-id -> bestandsnaam
    2209: "tapwater",
    2210: "warmte",
    2211: "koeling",
    2212: "kwh",
}
WONING = 363  # groep van de woning op het portaal (prima-power.nl/verbruik/883/363): kosten per maand
HERE = Path(__file__).resolve().parent
INPUT = HERE / "Input"
DATAJS = HERE / "data.js"
OPGEHAALD = INPUT / "opgehaald.json"  # wanneer het portaal voor het laatst helemaal is uitgelezen
KOSTEN = INPUT / "kosten.json"  # kosten per maand; groeit aan, want het portaal toont misschien niet alles
LOG = HERE / "ophalen.log"
CRED_TARGET = "Prima Energie vergelijker (prima-power.nl)"
TASK_NAME = "Prima Energie ophalen"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) energie-vergelijker"


# ---------------------------------------------------------------- logging
def log(msg: str, quiet: bool = False) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    if not quiet:
        print(msg)
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-300:] if LOG.exists() else []
        lines.append(line)
        LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------- Windows Referentiebeheer
WINDOWS = sys.platform == "win32"
if WINDOWS:
    import ctypes
    import ctypes.wintypes as wt

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR), ("Comment", wt.LPWSTR),
            ("LastWritten", wt.FILETIME), ("CredentialBlobSize", wt.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_char)), ("Persist", wt.DWORD),
            ("AttributeCount", wt.DWORD), ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR),
        ]

    CRED_TYPE_GENERIC, CRED_PERSIST_LOCAL_MACHINE = 1, 2
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _adv.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    _adv.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wt.DWORD]
    _adv.CredDeleteW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD]
    _adv.CredFree.argtypes = [ctypes.c_void_p]


def cred_read():
    env_user, env_pw = os.environ.get("PRIMA_EMAIL"), os.environ.get("PRIMA_WACHTWOORD")
    if env_user and env_pw:  # cloud: uit omgevingsvariabelen (GitHub-geheimen)
        return env_user, env_pw
    if not WINDOWS:
        return None
    p = ctypes.POINTER(CREDENTIAL)()
    if not _adv.CredReadW(CRED_TARGET, CRED_TYPE_GENERIC, 0, ctypes.byref(p)):
        return None
    try:
        c = p.contents
        pw = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
        return c.UserName, pw
    finally:
        _adv.CredFree(p)


def cred_write(user: str, pw: str) -> None:
    if not WINDOWS:
        return
    blob = pw.encode("utf-16-le")
    buf = ctypes.create_string_buffer(blob, len(blob))
    c = CREDENTIAL()
    c.Type = CRED_TYPE_GENERIC
    c.TargetName = CRED_TARGET
    c.UserName = user
    c.CredentialBlobSize = len(blob)
    c.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
    c.Persist = CRED_PERSIST_LOCAL_MACHINE
    if not _adv.CredWriteW(ctypes.byref(c), 0):
        raise OSError(f"Opslaan in Referentiebeheer mislukt (fout {ctypes.get_last_error()})")


def cred_delete() -> bool:
    if not WINDOWS:
        return False
    return bool(_adv.CredDeleteW(CRED_TARGET, CRED_TYPE_GENERIC, 0))


def ask_credentials():
    print("Inloggegevens voor prima-power.nl (worden veilig bewaard in Windows Referentiebeheer).")
    user = input("E-mail: ").strip()
    pw = getpass.getpass("Wachtwoord (je ziet niets tijdens het typen): ")
    if not user or not pw:
        raise SystemExit("E-mail en wachtwoord zijn verplicht.")
    return user, pw


# ---------------------------------------------------------------- portaal
class LoginError(Exception):
    pass


class Portal:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def _req(self, url, data=None, headers=None):
        h = {"User-Agent": UA}
        h.update(headers or {})
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        return self.opener.open(urllib.request.Request(url, data=body, headers=h), timeout=60)

    def login(self, user, pw):
        path = "/user/login?redirect=grafieken%2F2210"
        try:
            self._req(BASE + path).read()  # sessiecookie ophalen
        except urllib.error.HTTPError as e:  # de inlogpagina antwoordt zelf met 401
            e.read()
        try:
            r = self._req(BASE + path, {"email": user, "password": pw},
                          {"Content-Type": "application/x-www-form-urlencoded", "Referer": BASE + path})
            final, html = r.geturl(), r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise LoginError(f"Inloggen geweigerd (HTTP {e.code}). Klopt het e-mailadres/wachtwoord?") from None
        if "/user/login" in final and 'name="password"' in html:
            raise LoginError("Inloggen mislukt: het portaal toont opnieuw het inlogscherm. Klopt het wachtwoord?")

    def parameter(self, pid):
        try:
            r = self._req(f"{BASE}/api/parameter/{pid}?action=graph",
                          headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
                                   "Referer": f"{BASE}/grafieken/{pid}"})
            raw = r.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise LoginError(f"Geen toegang tot parameter {pid} (HTTP {e.code}).") from None
            raise
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("values"), list) or not data["values"]:
            raise ValueError(f"Onverwacht antwoord voor parameter {pid}")
        return data, raw

    def usage(self, group):
        """Verbruik en kosten per maand (de tabellen op /verbruik)."""
        r = self._req(f"{BASE}/api/group/{group}?action=usage",
                      headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest",
                               "Referer": f"{BASE}/verbruik"})
        return json.loads(r.read().decode("utf-8"))["usage_blocks"]


# ---------------------------------------------------------------- kosten per maand
def cost_month(b: dict) -> dict:
    """Eén maand: verbruik (GJ) en kosten (euro). Het portaal zet de kosten van warmte en tapwater samen
    bij 'hot' (zelfde prijs per GJ); hier worden ze naar verbruik gesplitst."""
    sec = lambda s: int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    hot, tap = b["specs"]["hot"], b["specs"]["hot_water"]
    q_hot, q_tap = float(hot["diff"] or 0), float(tap["diff"] or 0)
    c_hot, c_tap = float(hot["cost"] or 0), float(tap["cost"] or 0)
    if not c_tap and q_hot + q_tap > 0:
        c_tap = c_hot * q_tap / (q_hot + q_tap)
        c_hot -= c_tap
    total = float(b["cost"]["hot_cold"]["cost"])
    return {"s": sec(b["start"]), "e": sec(b["end"]), "vol": bool(b.get("full")),
            "warmte": round(q_hot, 3), "tapwater": round(q_tap, 3),
            "k_warmte": round(c_hot, 2), "k_tapwater": round(c_tap, 2),
            "vast": round(total - c_hot - c_tap, 2), "totaal": round(total, 2)}


def load_costs() -> dict:
    try:
        d = json.loads(KOSTEN.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def update_costs(blocks: list) -> int:
    """Voegt de maanden van het portaal toe aan kosten.json; eerder bewaarde maanden blijven staan."""
    months = load_costs()
    for b in blocks:
        months[b["middle"][:7]] = cost_month(b)
    tmp = KOSTEN.with_suffix(".tmp")
    tmp.write_text(json.dumps(months, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(KOSTEN)
    return len(months)


# ---------------------------------------------------------------- data.js (compact formaat)
def num(x):
    if isinstance(x, dict):
        x = x.get("parsedValue")
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def compact(param: dict) -> dict:
    """Alleen wat de vergelijker nodig heeft: tijdstip, meterstand, geïnterpoleerd-vlag, eenheid."""
    t, v, interp = [], [], []
    unit = cunit = None
    factor = 1.0
    for rec in param["values"]:
        if not rec or rec.get("deleted"):
            continue
        ts = (rec.get("import_") or {}).get("created_at") or rec.get("created_at")
        val = num(rec.get("value_i"))
        if not ts or val is None:
            continue
        try:
            sec = int(dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
        except ValueError:
            continue
        if rec.get("interpolated"):
            interp.append(len(t))
        t.append(sec)
        v.append(int(val) if val.is_integer() else round(val, 4))
        unit = unit or rec.get("unit")
        conv = rec.get("converted")
        if cunit is None and isinstance(conv, list) and len(conv) > 1 and val:
            c = num(conv[0])
            if c is not None and conv[1]:
                cunit, factor = conv[1], float(f"{c / val:.6g}")
    return {"id": param.get("id"), "title": param.get("title"), "unit": unit, "cunit": cunit,
            "factor": factor, "t": t, "v": v, "i": interp}


PBKDF2_ITER = 310_000


def encrypt(text: str, password: str) -> dict:
    """Versleutelt voor de browser (WebCrypto): zlib + AES-256-GCM, sleutel via PBKDF2-SHA256."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # alleen nodig in de cloud
    salt, iv = os.urandom(16), os.urandom(12)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITER, 32)
    ct = AESGCM(key).encrypt(iv, zlib.compress(text.encode("utf-8"), 9), None)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return {"v": 1, "iter": PBKDF2_ITER, "z": 1, "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)}


HOURS_DIR = None  # map met uren/*.json van de NAS (prima-energie-data), via --uren


def load_hours(folder) -> dict:
    """Uurverbruik (Wh) uit de maandbestanden van de NAS, compact: begintijd + reeks met null voor gaten."""
    wh = {}
    for f in sorted(Path(folder, "uren").glob("*.json")):
        try:
            wh.update({int(k): v for k, v in json.loads(f.read_text(encoding="utf-8")).get("uren", {}).items()})
        except (ValueError, OSError, AttributeError) as e:
            log(f"Waarschuwing: {f.name} overgeslagen ({e})", True)
    if not wh:
        return None
    t0, t1 = min(wh), max(wh)
    return {"t0": t0, "dt": 3600,
            "wh": [None if wh.get(t) is None else round(wh[t]) for t in range(t0, t1 + 3600, 3600)]}


STANDEN_DAGEN = 62  # zoveel dagen meterstanden gaan mee naar de pagina


def load_readings(folder) -> dict:
    """Meterstanden (kWh) van de YouLess uit dezelfde maandbestanden, alleen de recente."""
    kwh = {}
    for f in sorted(Path(folder, "uren").glob("*.json")):
        try:
            kwh.update({int(k): v for k, v in json.loads(f.read_text(encoding="utf-8")).get("standen", {}).items()})
        except (ValueError, OSError, AttributeError):
            pass  # load_hours heeft dit bestand al gemeld
    if not kwh:
        return None
    t = [k for k in sorted(kwh) if k >= max(kwh) - STANDEN_DAGEN * 86400]
    return {"t": t, "kwh": [kwh[k] for k in t]}


def portal_time():
    """Tijdstip van de laatste geslaagde uitlezing van het portaal, of None als dat niet bekend is."""
    try:
        return dt.datetime.fromisoformat(json.loads(OPGEHAALD.read_text(encoding="utf-8"))["opgehaald"]).isoformat()
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_datajs(params: list) -> None:
    payload = {"generated": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
               "portaal": portal_time(),
               "params": [compact(p) for p in params]}
    costs = load_costs()
    if costs:
        payload["kosten"] = [costs[m] for m in sorted(costs)]
    if HOURS_DIR:
        hours = load_hours(HOURS_DIR)
        if hours:
            payload["uren"] = hours
            log(f"  uurdata: {sum(v is not None for v in hours['wh'])} uren")
        readings = load_readings(HOURS_DIR)
        if readings:
            payload["standen"] = readings
            log(f"  meterstanden YouLess: {len(readings['t'])}")
    text = json.dumps(payload, separators=(",", ":"))
    page_pw = os.environ.get("PRIMA_PAGINA_WACHTWOORD")
    if page_pw:
        line = "window.PRIMA_ENC = " + json.dumps(encrypt(text, page_pw), separators=(",", ":")) + ";\n"
    else:
        line = "window.PRIMA_DATA = " + text + ";\n"
    tmp = DATAJS.with_suffix(".tmp")
    tmp.write_text("// Automatisch gemaakt door ophalen.py - niet handmatig aanpassen\n" + line, encoding="utf-8")
    tmp.replace(DATAJS)


# ---------------------------------------------------------------- GitHub-geheimen
def set_github_secrets(repo: str) -> int:
    """Zet inloggegevens (uit Referentiebeheer) en een zelfgekozen paginawachtwoord als GitHub-geheimen."""
    cred = cred_read()
    if cred is None:
        print("Nog geen inloggegevens opgeslagen; die worden nu gevraagd.")
        cred = ask_credentials()
    print("Kies het wachtwoord waarmee je de pagina op je telefoon opent (minstens 10 tekens;")
    print("niet je prima-power-wachtwoord). Je ziet niets tijdens het typen.")
    while True:
        p1 = getpass.getpass("Paginawachtwoord: ")
        if len(p1) < 10:
            print("Te kort, minstens 10 tekens.")
            continue
        if getpass.getpass("Nogmaals: ") == p1:
            break
        print("De twee wachtwoorden zijn niet gelijk, probeer opnieuw.")
    for name, value in (("PRIMA_EMAIL", cred[0]), ("PRIMA_WACHTWOORD", cred[1]), ("PRIMA_PAGINA_WACHTWOORD", p1)):
        r = subprocess.run(["gh", "secret", "set", name, "--repo", repo], input=value, text=True,
                           capture_output=True)
        if r.returncode:
            print(f"Instellen van {name} mislukt: {r.stderr.strip()}")
            return 1
        print(f"  {name} ingesteld")
    print("Klaar. Start nu de eerste verversing met:  gh workflow run ververs.yml --repo " + repo)
    return 0


def params_from_input() -> list:
    found = {}
    for f in sorted(INPUT.glob("*")):
        if f.suffix.lower() not in (".json", ".txt"):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if isinstance(d, dict) and isinstance(d.get("values"), list):
            prev = found.get(d.get("id"))
            if prev is None or f.stat().st_mtime > prev[0]:  # nieuwste bestand per parameter
                found[d.get("id")] = (f.stat().st_mtime, d)
    return [d for _, d in found.values()]


# ---------------------------------------------------------------- Taakplanner
TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Haalt dagelijks de energiedata op uit het Prima Power-portaal voor energie-vergelijker.html</Description></RegistrationInfo>
  <Triggers>
    <CalendarTrigger><StartBoundary>2026-01-01T{time}:00</StartBoundary><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>
{logon}  </Triggers>
  <Principals><Principal id="Author"><UserId>{user}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{exe}</Command><Arguments>"{script}" --stil</Arguments><WorkingDirectory>{cwd}</WorkingDirectory></Exec>
  </Actions>
</Task>
"""


def xml_esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def install_task(time: str) -> None:
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")  # geen consolevenster
    if pyw.exists():
        exe = pyw
    # Zonder beheerdersrechten moet het eigen account expliciet in de taak staan (anders: 'Toegang geweigerd')
    user = xml_esc(subprocess.run(["whoami"], capture_output=True, text=True).stdout.strip()
                   or os.environ.get("USERDOMAIN", "") + "\\" + os.environ.get("USERNAME", ""))

    def create(with_logon: bool):
        logon = f"    <LogonTrigger><UserId>{user}</UserId><Delay>PT5M</Delay></LogonTrigger>\n" if with_logon else ""
        xml = TASK_XML.format(time=time, exe=xml_esc(str(exe)), script=xml_esc(str(Path(__file__).resolve())),
                              cwd=xml_esc(str(HERE)), user=user, logon=logon)
        with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-16") as fh:
            fh.write(xml)
            path = fh.name
        try:
            return subprocess.run(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", path, "/F"],
                                  capture_output=True, text=True)
        finally:
            os.unlink(path)

    r = create(True)
    if r.returncode == 0:
        print(f"Taak '{TASK_NAME}' aangemaakt: dagelijks om {time} en 5 minuten na het inloggen op Windows "
              "(wordt ingehaald als de pc op dat moment uit stond).")
        return
    r = create(False)  # terugval: alleen dagelijks
    if r.returncode:
        raise SystemExit(f"Taak aanmaken mislukt: {r.stderr.strip() or r.stdout.strip()}")
    print(f"Taak '{TASK_NAME}' aangemaakt: dagelijks om {time} (wordt ingehaald als de pc op dat moment uit stond).")


def remove_task() -> None:
    r = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True, text=True)
    print("Taak verwijderd." if r.returncode == 0 else f"Verwijderen mislukt: {r.stderr.strip()}")


# ---------------------------------------------------------------- hoofdprogramma
def fetch(quiet: bool, relogin: bool) -> int:
    cred = None if relogin else cred_read()
    if cred is None:
        if quiet:
            log("Geen inloggegevens gevonden. Draai eenmalig 'python ophalen.py' in een terminal.", quiet)
            return 2
        cred = ask_credentials()
        ask_save = True
    else:
        ask_save = False

    portal = Portal()
    try:
        portal.login(*cred)
        results = []
        for pid, name in PARAMS.items():
            data, raw = portal.parameter(pid)
            INPUT.mkdir(exist_ok=True)
            out = INPUT / f"{name}.json"
            tmp = out.with_suffix(".tmp")
            tmp.write_bytes(raw)
            tmp.replace(out)
            last = data["values"][-1].get("created_at", "?")
            log(f"  {name:<9} ({pid}): {len(data['values'])} waarden, laatste {last[:10]}", quiet)
            results.append(data)
        try:  # de meterstanden gaan door, ook als dit mislukt (geen bedragen in het logboek: dat is openbaar in de cloud)
            log(f"  kosten   : {update_costs(portal.usage(WONING))} maanden", quiet)
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log(f"Waarschuwing: kosten niet bijgewerkt ({type(e).__name__})", quiet)
        now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        OPGEHAALD.write_text(json.dumps({"opgehaald": now}), encoding="utf-8")
    except LoginError as e:
        log(f"FOUT: {e}", quiet)
        if not quiet:
            print("Probeer 'python ophalen.py --opnieuw-inloggen' als je wachtwoord is gewijzigd.")
        return 3
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
        log(f"FOUT bij ophalen: {e}", quiet)
        return 4

    if ask_save:
        cred_write(*cred)
        log("Inloggegevens opgeslagen in Windows Referentiebeheer.", quiet)
    write_datajs(results)
    log(f"Klaar: {DATAJS.name} bijgewerkt. Ververs energie-vergelijker.html in je browser.", quiet)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Energiedata ophalen uit het Prima Power-portaal")
    ap.add_argument("--stil", action="store_true", help="geen vragen stellen (voor Taakplanner)")
    ap.add_argument("--opnieuw-inloggen", action="store_true", help="nieuwe inloggegevens opgeven")
    ap.add_argument("--vergeet", action="store_true", help="opgeslagen inloggegevens verwijderen")
    ap.add_argument("--alleen-datajs", action="store_true", help="data.js maken uit Input/ zonder internet")
    ap.add_argument("--uren", metavar="MAP", help="YouLess-uurdata uit MAP/uren/*.json meenemen")
    ap.add_argument("--taak-installeren", nargs="?", const="07:30", metavar="UU:MM",
                    help="dagelijkse taak aanmaken (standaard 07:30)")
    ap.add_argument("--taak-verwijderen", action="store_true", help="dagelijkse taak verwijderen")
    ap.add_argument("--github-geheimen", nargs="?", const="JTvanVugt/prima-energie", metavar="EIGENAAR/REPO",
                    help="inloggegevens en paginawachtwoord als geheimen in GitHub zetten")
    a = ap.parse_args()
    global HOURS_DIR
    HOURS_DIR = a.uren

    if a.github_geheimen:
        return set_github_secrets(a.github_geheimen)
    if a.vergeet:
        print("Inloggegevens verwijderd." if cred_delete() else "Er waren geen inloggegevens opgeslagen.")
        return 0
    if a.taak_verwijderen:
        remove_task()
        return 0
    if a.taak_installeren:
        install_task(a.taak_installeren)
        if not cred_read():
            print("Let op: er zijn nog geen inloggegevens opgeslagen. Draai eerst 'python ophalen.py'.")
        return 0
    if a.alleen_datajs:
        params = params_from_input()
        if not params:
            print("Geen bruikbare bestanden in Input/ gevonden.")
            return 1
        write_datajs(params)
        print(f"{DATAJS.name} gemaakt uit {len(params)} bestanden: " + ", ".join(p.get('title', '?') for p in params))
        return 0
    return fetch(a.stil, a.opnieuw_inloggen)


if __name__ == "__main__":
    sys.exit(main())
