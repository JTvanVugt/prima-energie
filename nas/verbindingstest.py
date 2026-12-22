"""
Verbindingstest voor de Synology NAS (alleen Python-standaardbibliotheek).

Controleert of Python vanaf de NAS een beveiligde verbinding met GitHub kan maken,
en welke certificatenbundel daarvoor nodig is. Het resultaat komt in
verbindingstest.txt, naast dit script. Er wordt niets verstuurd behalve een
gewone, anonieme aanvraag aan api.github.com.

Uitvoeren via DSM: Taakplanner -> Maken -> Geplande taak -> Door gebruiker gedefinieerd script
  opdracht: python3 /volume1/scripts/youless/verbindingstest.py
"""
import os
import platform
import ssl
import sys
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().with_name("verbindingstest.txt")
URL = "https://api.github.com/zen"
CA_CANDIDATES = [
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/cert.pem",
    "/usr/syno/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
]

lines = []


def out(s=""):
    lines.append(str(s))


def attempt(label, ctx):
    try:
        req = urllib.request.Request(URL, headers={"User-Agent": "verbindingstest"})
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            out(f"  OK   {label}: HTTP {r.status}")
            return True
    except Exception as e:  # noqa: BLE001 - we willen elke fout zien
        out(f"  FOUT {label}: {type(e).__name__}: {e}")
        return False


out(f"Python:   {sys.version.split()[0]} ({sys.executable})")
out(f"Systeem:  {platform.platform()} / {platform.machine()}")
out(f"OpenSSL:  {ssl.OPENSSL_VERSION}")
paths = ssl.get_default_verify_paths()
out(f"Standaard certificaten: cafile={paths.cafile} capath={paths.capath}")
out(f"Gebruiker: uid={os.getuid() if hasattr(os, 'getuid') else '-'}")
out()
out(f"Verbinding met {URL}:")
ok = attempt("standaardinstellingen", ssl.create_default_context())
if not ok:
    for ca in CA_CANDIDATES:
        if os.path.exists(ca):
            if attempt(f"met {ca}", ssl.create_default_context(cafile=ca)):
                out(f"  -> gebruik deze bundel: {ca}")
                break
        else:
            out(f"  --   {ca} bestaat niet")
out()
out("Klaar.")
OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
print("\n".join(lines))
