# Uurdata van de YouLess via de Synology NAS

Elk uur leest de NAS het uurverbruik en de meterstand uit de YouLess en zet ze in de privé-repository
`prima-energie-data` op GitHub. Elke upload start daar een kleine workflow, die de pagina
opnieuw laat maken met het verbruik erin.

```
YouLess ──► NAS (elk uur, 5 over) ──► prima-energie-data (privé) ──► pagina (rond 10 over)
```

## 1. GitHub-sleutels maken

Ga op github.com naar **Settings → Developer settings → Personal access tokens →
Fine-grained tokens → Generate new token**. Maak er twee:

| | Sleutel A: voor de NAS | Sleutel B: voor de pagina |
|---|---|---|
| Token name | `YouLess NAS` | `Pagina leest uurdata` |
| Expiration | zo lang mogelijk (bijv. 1 jaar) | zo lang mogelijk |
| Repository access | *Only select repositories* → `prima-energie-data` | *Only select repositories* → `prima-energie-data` |
| Permissions → Contents | **Read and write** | **Read-only** |

Andere rechten zijn niet nodig. GitHub mailt je voordat een sleutel verloopt; maak dan
een nieuwe en vervang hem op dezelfde plek.

**Sleutel B** zet je als geheim bij de pagina. In een terminal in de projectmap:

```
gh secret set DATA_TOKEN --repo JTvanVugt/prima-energie
```

Plak de sleutel als erom gevraagd wordt. (Of via github.com: repository `prima-energie`
→ Settings → Secrets and variables → Actions → New repository secret, naam `DATA_TOKEN`.)

**Sleutel A** komt in stap 2 op de NAS.

**Sleutel C** laat een upload de pagina verversen: alleen toegang tot `prima-energie`, met
het recht **Actions: Read and write**. Zet hem als geheim in de data-repository:

```
gh secret set VERVERS_TOKEN --repo JTvanVugt/prima-energie-data
```

De workflow staat in `prima-energie-data`: `.github/workflows/ververs-pagina.yml`. Is sleutel C
verlopen, dan ververst de pagina alleen nog via de planning van GitHub, die vaak uren achterloopt.

## 2. Script op de NAS zetten

1. Kopieer met File Station naar de map `scripts/youless` (dezelfde map als de
   verbindingstest):
   - `youless_nas.py`
   - `youless.voorbeeld.ini`
2. Hernoem `youless.voorbeeld.ini` naar **`youless.ini`** en open het in een teksteditor
   (bijv. Text Editor uit het Pakketcentrum, of op de laptop bewerken en terugzetten).
   Vul bij `token =` **sleutel A** in. Het adres `192.168.2.33` staat er al.
3. Scherm het bestand af: rechtermuisklik op `youless.ini` → **Eigenschappen →
   Machtiging**, en zorg dat alleen jouw account het kan lezen.
4. De verbindingstest (`verbindingstest.py` en `verbindingstest.txt`) mag je weggooien.

## 3. Taak maken in de Taakplanner

**Configuratiescherm → Taakplanner → Maken → Geplande taak → Door gebruiker
gedefinieerd script**

- **Algemeen**: taak `YouLess uurdata`, gebruiker: **je eigen account** (niet `root`).
- **Schema**: dagelijks; eerste uitvoertijd **00:05**; frequentie **elk uur**;
  laatste uitvoertijd **23:05**.
- **Taakinstellingen** → Opdracht:
  ```
  python3 /volume1/scripts/youless/youless_nas.py
  ```
  Pas het pad aan als de map ergens anders staat.
- Optioneel: vink *Uitvoeringsgegevens per e-mail verzenden* aan met *alleen wanneer het
  script abnormaal wordt beëindigd*. Dan krijg je een mail als het mislukt (als de NAS
  e-mail kan versturen).

Selecteer de taak en klik **Uitvoeren**. In de map verschijnen:

- `youless.log`: wat er gebeurde, bijv.
  `YouLess: 70 pagina's gelezen, 3 nieuwe en 0 gewijzigde uren` en
  `GitHub: 2026-12 bijgewerkt`.
- `uren.json`: het volledige archief op de NAS. Niet weggooien: de YouLess zelf bewaart
  maar ongeveer 70 dagen.

## Controleren

- Een paar minuten na de eerstvolgende upload (5 over het uur) staat boven de uurprijzen het blok
  **Verbruik** op de pagina.
- Onderaan "Per uur" staat **Meterstand controleren**: de YouLess-stand naast die van het
  portaal. Is er een groot vast verschil, stel dan in de YouLess de beginstand in op wat de
  meter in de meterkast aangeeft.
- Op github.com zie je in `prima-energie-data` de map `uren` met een bestand per maand.

## Als het niet werkt

| Melding in youless.log | Oplossing |
|---|---|
| `FOUT bij uitlezen YouLess` | Staat de YouLess nog op 192.168.2.33? Geef hem een vast adres via DHCP-reservering in de router. |
| `De YouLess vraagt een wachtwoord` | Vul `wachtwoord =` in bij `[youless]`. |
| `Uploaden ... mislukt (HTTP 401)` | Sleutel A is verlopen of verkeerd overgenomen. |
| `Uploaden ... mislukt (HTTP 403/404)` | Sleutel A heeft geen toegang tot `prima-energie-data`, of niet het recht *Contents: Read and write*. |

## Nog te controleren

Bij de overgang naar zomertijd (28 maart 2027) en wintertijd (31 oktober 2027): kloppen de
uren rond 02:00–03:00? De YouLess logt in Nederlandse kloktijd, en het is niet
gedocumenteerd hoe hij een dag van 23 of 25 uur logt.
