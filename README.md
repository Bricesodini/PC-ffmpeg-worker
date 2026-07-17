# OpenReview ffmpeg worker

Worker FFmpeg pour OpenReview, compatible avec les appels `batch_generate_thumbs.py`.

## Endpoints

- `GET /health`
- `GET /probe`
- `POST /probe`
- `POST /thumb`
- `POST /poster`
- `POST /scrub`
- `POST /luminance`
- `POST /sprite`
- `POST /thumb/path`
- `POST /poster/path`
- `POST /scrub/path`

## Démarrage

```powershell
cd C:\openreview-worker
.\install-worker.ps1
```

À exécuter dans PowerShell administrateur.
Le script installe une tâche planifiée système `OpenReviewWorkerWatchdog` qui démarre au boot et lance le worker automatiquement.
Aucune session interactive Brice n’est requise pour le démarrage automatique.

Redéploiement autonome :

```powershell
.\redeploy-worker.ps1
```

Le worker écoute sur `http://127.0.0.1:8098`.

## Configuration

### ALLOWED_ROOTS

Délimite les chemins SMB/mount autorisés pour les endpoints `/path`.

### Capacités FFmpeg (canari)

Variables d’environnement disponibles :

- `GLOBAL_FFMPEG_CAP` : plafond global (canari 2+2 = `4`)
- `BYTES_FFMPEG_CAP` : capacité des routes non path (défaut `1`)
- `REVIEW_FFMPEG_CAP` : capacité pour `\\bricesodini\Video_editing\Review` (canari `2`)
- `FILMS_DEF_FFMPEG_CAP` : capacité pour `\\bricesodini\Video_editing\Films DEF` (canari `2`)
- `REVIEW_BUCKET_ROOTS` / `FILMS_DEF_BUCKET_ROOTS` : racines UNC de routage

Exemple :

```powershell
$env:ALLOWED_ROOTS="\\bricesodini\Video_editing\Review"
```

Plusieurs roots :

```powershell
$env:ALLOWED_ROOTS="\\nas1\share1;\\nas2\share2"
```

Par défaut, si `ALLOWED_ROOTS` est vide, les endpoints `/path` sont refusés.
Les roots UNC sont comparés sans `abspath()` côté worker.
Pour un mode dev explicite :

```powershell
$env:ALLOW_ALL_PATHS="1"
```

### FFMPEG_DIR

Optionnel si `ffmpeg.exe` et `ffprobe.exe` sont déjà dans le `PATH`.

```powershell
$env:FFMPEG_DIR="C:\ffmpeg\bin"
```

## Exemples PowerShell

### Thumbnail

```powershell
$body = @{ file_path = "\\bricesodini\Video_editing\Review\Safari\2026_07\BAB Guépards.mp4" } | ConvertTo-Json -Compress; Invoke-WebRequest -Uri "http://127.0.0.1:8098/thumb/path?seek=1&max_width=320&max_height=180" -Method Post -ContentType "application/json" -Body $body -OutFile "test_thumb.jpg"
```

### Poster

```powershell
$body = @{ file_path = "\\bricesodini\Video_editing\Review\Safari\2026_07\BAB Guépards.mp4" } | ConvertTo-Json -Compress; Invoke-WebRequest -Uri "http://127.0.0.1:8098/poster/path?seek=1&max_width=1280&max_height=720" -Method Post -ContentType "application/json" -Body $body -OutFile "test_poster.jpg"
```

### Scrub

```powershell
$body = @{ file_path = "\\bricesodini\Video_editing\Review\Safari\2026_07\BAB Guépards.mp4" } | ConvertTo-Json -Compress; Invoke-WebRequest -Uri "http://127.0.0.1:8098/scrub/path?duration=5&frame_count=10&tile_width=320&tile_height=180&fmt=webp" -Method Post -ContentType "application/json" -Body $body -OutFile "test_scrub.webp"
```

## Tests

```powershell
pytest -q
```

## Notes

- Les endpoints `/thumb/path`, `/poster/path` et `/scrub/path` ne chargent pas la vidéo en mémoire côté NAS.
- `ALLOWED_ROOTS` protège contre les chemins hors partage autorisé.
- Les logs incluent `request_id`, méthode, path, statut, durée et client.
- `GET /health` expose aussi `allowed_roots` et `allow_all_paths`.
- Les bodies JSON et vidéo sont lus avec une limite configurable (`MAX_JSON_BODY_BYTES`, `MAX_VIDEO_BODY_BYTES`).
- Le démarrage automatique repose sur une tâche planifiée système au boot, pas sur une session utilisateur.
- `redeploy-worker.ps1` stoppe le worker et le watchdog avant de refaire le déploiement.
