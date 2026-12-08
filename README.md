# Puck Desk

Eishockey-Dashboard (PWA) für GitHub Pages. GitHub Actions ruft alle 30 Minuten `fetch.py` auf und schreibt `public/data.js`; die Seite lädt die Daten jede Minute neu.

## Einrichtung
1. Neues Repository anlegen (z. B. `PuckDesk`), alle Dateien aus diesem Paket hochladen (Ordnerstruktur beibehalten, auch `.github/workflows/update.yml`).
2. Settings → Pages → Source: **GitHub Actions**.
3. Actions → „Update data“ → **Run workflow**. Nach 2–3 Minuten ist die Seite unter `https://<name>.github.io/<repo>/` erreichbar.

## Anpassen (config.json)
- `teams`: Name, Ligen, `match` (Regex auf Teamnamen in den Quellen), Farbe, Website/Shop, News-Suchbegriff.
- `leagues`: Quellen und amtierende Meister (Meister jedes Jahr von Hand aktualisieren).
- `players`: NHL-Spieler-IDs (aus der URL auf nhl.com).
- `national`: Kader-Pool, Bundestrainer, manuell gepflegte Spiele (z. B. Deutschland Cup).

## Jährlich prüfen
- `leagues.chl.standings`: Dateiname der CHL-Tabelle ist saisonabhängig.
- `leagues.ha.sid`: Saison-ID der HockeyAllsvenskan auf stats.swehockey.se.
- `leagues.liiga.season` / `leagues.icehl.season`.
- Auf-/Abstiege (z. B. MoDo: HockeyAllsvenskan ↔ SHL) in `teams[].leagues`.

## Quellen
NHL: api-web.nhle.com · DEL: penny-del.org · SHL: shl.se · HockeyAllsvenskan: stats.swehockey.se · Liiga: liiga.fi · ICE Hockey League: Spielplan-Datei der Liga (Tabelle wird aus Ergebnissen berechnet) · Norwegen: ehl.no · CHL: chl.hockey · Nationalteam: 365Scores + config · News: Google News
