# kalo-ha — Home Assistant Integration für Kalo-Verbrauchsdaten

Custom Integration für [meine.kalo.de](https://meine.kalo.de/bewohnerportal/) (Bewohnerportal von Kalo/Beyonnex): zeigt den **kumulierten Gesamtverbrauch** für Wärme und Warmwasser als Sensoren; die **Monatswerte** (kWh/Monat) laufen als Langzeit-External-Statistics.

Kein offizieller API-Zugang vorhanden — die Integration spricht die interne API des Bewohnerportals (`api2.beyonnex.io/uvi/resident-api`) mit denselben Tokens an, die auch das SPA nutzt.

## Architektur (reverse-engineered, Stand 2026-12)

```
Keycloak (meine.kalo.de/auth/realms/consumer, Client "web", öffentlich)
  └─ Authorization Code + PKCE (S256) über das normale HTML-Login-Formular
     (Password-Grant und Device-Flow sind für den Client deaktiviert!)
  └─ access_token: 300 s · refresh_token: 1800 s Idle-Fenster, rotiert bei
     jeder Nutzung (Fenster resetet) · Client-Session-Max (~10 h) → danach
     kompletter Re-Login mit den hinterlegten Zugangsdaten
Beyonnex-API (api2.beyonnex.io/uvi/resident-api, Bearer-Token)
  ├─ GET /v2/residents/{sub}                       → IDs (Billing/Residential Unit, Occupancy)
  ├─ GET …/consumptions-report                     → 24 Monate Historie (rollierend)
  └─ GET …/consumption-details                     → letzter Monat + Vorjahres-/Referenzvergleich
```

- `accountId` = `sub`-Claim des ID-Tokens; die Report-URL nutzt die `residentialUnitNumber` (nicht die UUID).
- Tokens werden **nie persistiert** — nur E-Mail/Passwort in der Config-Entry (HA-Standard, Klartext in `.storage`).
- Der Refresh-Token lebt nur 30 min Idle → der Coordinator wakes alle 15 min für einen Token-Keepalive (Reset des Fensters) und lädt Daten nur alle 6 h.

## Installation

1. `custom_components/kalo/` nach `<HA-Config>/custom_components/kalo/` kopieren.
2. Home Assistant neu starten.
3. Einstellungen → Geräte & Dienste → Integration hinzufügen → **„Kalo"** → E-Mail + Passwort des Bewohnerportals eingeben.

Die Integration validiert beim Hinzufügen sofort Login + Datenabruf.

## Entitäten

Pro Konto ein Gerät („Kalo <Ort>") mit zwei Sensoren:

| Sensor | State | Attribute |
|---|---|---|
| Wärmeverbrauch gesamt | **kumulierter Gesamtverbrauch** (kWh) | `data_since` (erster gezählter Monat) |
| Warmwasserverbrauch gesamt | dito, Warmwasser | `data_since` |

Gesamt-Sensoren: `state_class: total_increasing` + `device_class: energy`
→ im Energy-Dashboard nutzbar; HA führt sie abinstallationseigen in der
Langzeitstatistik fort.

### Monatswerte als External-Statistics

Die Monatswerte führen keine eigenen Sensoren mehr, sondern werden nach
jedem erfolgreichen Datenabruf als **Langzeit-External-Statistics**
geschrieben (`kalo:heizung_monat` / `kalo:warmwasser_monat`, abfragbar
über Developer Tools → Actions → `recorder.get_statistics`): alle Monate
des API-Fensters, jeweils unter dem Monat, zu dem der Verbrauch gehört
(nicht unter dem Abrufdatum). Idempotent — Korrekturen vergangener Monate
aktualisieren die bestehende Zeile. Einheit folgt den API-Daten
(kWh/energy bzw. m³/volume).

### Der Gesamt-Sensor

Die API liefert ein **rollendes 24-Monats-Fenster** — ein einfaches Aufsummieren
würde den „Gesamt"-Wert jeden Monat drücken (der älteste Monat fällt aus dem
Fenster raus). Darum führt die Integration einen eigenen Zähler:

- **Seed** bei der ersten Einrichtung: Summe des damaligen 24-Monats-Fensters
  (Attribut `data_since` zeigt den ersten gezählten Monat, z. B. `2024-12`).
- **Neue Monate** im Fenster → ihr Wert wird aufaddiert.
- **Korrekturen** vergangener Monate (geschätzt → final) → Differenz wird nachjustiert.
- **Monate, die aus dem Fenster rollen** → bleiben gezählt (der Zähler sinkt nie).

Der Zähler liegt persistent im Config-Entry (`cumulative`, `history_months`,
`history_since`) und übersteht Neustarts.

**Limitierungen:** rollierendes 24-Monats-Fenster (ältere Monate verschwinden aus der API — der Gesamt-Zähler behält sie aber bei); laufender Monat wird von der API nicht geliefert (nur abgeschlossene Monate); v1 nutzt die erste Occupancy (bei mehreren Einheiten erweiterbar).

## 24 Monate Historie in HA (Statistics-Import)

HAs eigene Historie beginnt erst ab dem Installationszeitpunkt — die Kalo-API kennt aber 24 Monate.
Die Integration importiert die Vergangenheit **über die offizielle Home-Assistant-Statistics-API**
(`recorder.statistics.async_import_statistics`, läuft durch die Recorder-Queue — **kein direkter DB-Zugriff**).
Seit die Monatswerte als External-Statistics laufen (siehe oben), gilt der
Import nur noch für die `sum`-Zeilen der beiden Gesamt-Sensoren:

- **Automatisch:** Nach der ersten Einrichtung werden die 24 Monate **einmalig**
  in die Langzeitstatistik importiert (Flag `history_imported` im Config-Entry).
  Monate, die danach erscheinen, führt HA selbst in der Statistik fort — der
  Gesamt-Sensor springt bei jeder Monatsveröffentlichung, und genau daraus
  compilat der Recorder eigene `sum`-Zeilen. Ein nochmaliger Import dieser Monate
  würde sie doppelt zählen, deshalb: importieren nur die Vergangenheit zum Seed-Zeitpunkt.
- **Manuell:** Developer Tools → Actions → `Kalo: Verbrauchshistorie importieren`
  (Service `kalo.import_history`) — für den Fall, dass der Auto-Import nicht greift.
  Mit `force: true` erneut ausführbar (repariert Zeilen; nutzt dabei den
  Seed-Snapshot `history_seed_months`, exakt die ursprünglich importierten Monate).

**Effekt:** Der **History-Graph** zeigt die vollen 24 Monate — für Zeiträume jenseits des Detailed-Fensters
des Recorders (Default 10 Tage) fällt HA automatisch auf die Langzeitstatistik zurück, und die wird
**nie gepurget**. Auch Statistik-Graphen und Exporte enthalten die Vergangenheit.

Anmerkung: Die Detailed-State-Historie (voll aufgelöst unter 10 Tagen) lässt sich nicht nachreichen —
dafür bietet HA keine API (nur DB-Interne), und für Monatsdaten ist sie sowieso sinnlos.

## Entwicklung & Testen (ohne Home Assistant)

```bash
# Einmaliger Login-Test: Formular-Flow + Token-Ablaufzeiten + API-Probe
python3 scripts/kalo_login.py --email du@example.com
# → schreibt .kalo_tokens.json (chmod 600, in .gitignore)

# Refresh-/Probe-Test mit gespeicherten Tokens (innerhalb 30-min-Fenster)
python3 scripts/kalo_probe.py

# Kompletter Test des Integrations-Datenlayers (nutzt exakt custom_components/kalo/api.py)
python3 scripts/kalo_test_integration.py            # gespeicherte Tokens
python3 scripts/kalo_test_integration.py --login    # voller headless Login (Frage ab)
```

## Dateien

- `custom_components/kalo/api.py` — async API-Client (Login/Refresh/Fetch), bewusst ohne HA-Imports testbar
- `custom_components/kalo/parse.py` — Pure-Funktionen zur Payload-Normalisierung (defensiv: Zahl **oder** `{"parsedValue": …}`-Objekt)
- `custom_components/kalo/__init__.py` — Coordinator (15-min-Keepalive, 6-h-Daten), Setup
- `custom_components/kalo/config_flow.py` — Setup + Reauth-Flow
- `custom_components/kalo/sensor.py` — die Gesamt-Sensoren (kumulierter Verbrauch)
- `custom_components/kalo/kalo_statistics.py` — Monatswerte als External-Statistics (`async_publish_months`)