# AstraMeter Schedule

Extension compagnon pour **[tomquist/AstraMeter](https://github.com/tomquist/AstraMeter)** ajoutant un **planificateur horaire et saisonnier** avec une interface web dédiée (`/schedule`) et un proxy transparent vers le dashboard AstraMeter (`/`).

## Fonctionnement

- **Surcharge transparente** : `astrameter-schedule` écoute par défaut sur le port `52501` (configurable via `LISTEN_PORT`) et relaie toutes les routes vers `astrameter:52500` sans modifier l'image d'origine.
- **Un seul point d'accès** :
  - `/` (et `/config`, `/api/status`, etc.) → dashboard AstraMeter avec un bouton flottant `⏱ Planning` en bas à droite ;
  - `/schedule` → interface web du planificateur ;
  - `/api/schedule*` → API JSON du planificateur.
- **Déclenchement aux transitions uniquement** : le scheduler n'envoie de commande que lors d'un changement de créneau (ou au démarrage si `sync_on_startup` est activé). Un forçage manuel sur le dashboard reste donc effectif jusqu'au créneau suivant.
- **Profil par défaut inclus (Bihoraire Wallonie 2026 — Hiver)** :
  - Mois actifs : **novembre à mars** (`11, 12, 1, 2, 3`)
  - Hors saison (avril → octobre) : passage automatique en **Mode Auto**
  - Créneaux 7j/7 en hiver :
    - `00:00` → Charge forcée **800 W**
    - `07:00` → **Mode Auto**
    - `11:00` → Charge forcée **800 W**
    - `17:00` → **Mode Auto**
    - `22:00` → Veille **0 W**

## Déploiement avec Docker Compose

L'image multi-architecture (`linux/amd64`, `linux/arm64`) est publiée automatiquement sur GitHub Container Registry :

```text
ghcr.io/abobier/astrameter-schedule:latest
```

1. Placez votre `config.ini` AstraMeter dans ce dossier (à côté de [docker-compose.yml](docker-compose.yml)).
2. Lancez la stack directement depuis l'image GHCR (ou décommentez `build: .` dans [docker-compose.yml](docker-compose.yml) pour compiler localement) :
   ```bash
   docker compose up -d
   ```
   Les variables `PUID` et `PGID` ajustent automatiquement les droits du dossier monté sur `/data` au démarrage.
3. Si vous utilisez un reverse proxy (ex. Nginx Proxy Manager sur `astrameter.example.lan`), pointez :
   - **Forward Hostname / IP** : `astrameter-schedule` *(ou l'IP de votre hôte Docker)*
   - **Forward Port** : `52501` *(ou la valeur choisie pour `LISTEN_PORT`)*
   - **Websockets Support** : activé

Vous accédez alors directement au dashboard AstraMeter sur `http://astrameter.example.lan` et au planificateur sur `http://astrameter.example.lan/schedule`.

> **Note réseau si `astrameter` utilise `network_mode: host`** : assurez-vous que `ASTRAMETER_URL` pointe vers une adresse joignable depuis `astrameter-schedule` (ou placez les deux conteneurs sur un réseau Docker commun si `astrameter` utilise `macvlan` + un réseau bridge partagé).

## Variables d'environnement

| Variable | Défaut | Description |
|---|---|---|
| `PUID` | `10001` | UID appliqué au dossier `/data` et au processus |
| `PGID` | `10001` | GID appliqué au dossier `/data` et au processus |
| `ASTRAMETER_URL` | `http://astrameter:52500` | URL interne du conteneur AstraMeter |
| `ASTRAMETER_HOST_HEADER` | `localhost:52500` | En-tête `Host` utilisé par les appels internes du scheduler |
| `SCHEDULE_FILE` | `/data/schedule.json` | Chemin du fichier JSON de persistance |
| `LISTEN_HOST` | `0.0.0.0` | Adresse d'écoute |
| `LISTEN_PORT` | `52501` | Port HTTP d'écoute |
| `POLL_INTERVAL_S` | `15` | Fréquence d'évaluation du planning (secondes) |
| `PROXY_ENABLED` | `true` | Active le reverse proxy vers AstraMeter |
| `TZ` | `Europe/Brussels` | Fuseau horaire utilisé pour les créneaux |

## API HTTP

- `GET /api/schedule` : état complet (`config`, `runtime`, `astrameter`)
- `PUT /api/schedule` : valide et enregistre le planning
- `POST /api/schedule/sync` : applique immédiatement le créneau actif
- `POST /api/schedule/override` : forçage manuel (`{"action": "charge"|"discharge"|"idle"|"auto", "power_w": 800}`)
- `GET /api/schedule/health` : healthcheck (`{"status": "ok"}`)

## Tests

```bash
python3 -m py_compile app/*.py tests/*.py
python3 -m unittest discover -s tests -v
```
