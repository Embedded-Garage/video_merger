# Video Merger — ExApp dla Nextclouda

Łączy filmy z folderu w jeden plik. Wczytuje klipy, pozwala je posortować, ułożyć ręcznie i odznaczyć zbędne, a potem renderuje wynik w tle przez ffmpeg i zapisuje go z powrotem w Nextcloudzie.

## Funkcje

- **Panel w górnym menu Nextclouda** (ikona „Video Merger”):
  - wybór folderu (przeglądarka folderów), opcjonalnie z podfolderami,
  - lista klipów z miniaturą, czasem trwania, rozdzielczością, FPS, kodekiem, datą nagrania i rozmiarem,
  - sortowanie po nazwie (naturalnie: `VID_2` przed `VID_10`), dacie nagrania (z metadanych), dacie modyfikacji, długości i rozmiarze, rosnąco albo malejąco,
  - ręczna kolejność: przeciąganie (desktop) albo przyciski ⤒ ↑ ↓ (telefon),
  - checkboxy decydujące, co trafi do wyniku, oraz podgląd klipu po kliknięciu miniatury,
  - wskaźnik, czy da się połączyć klipy **bez przekodowania**.
- **Ustawienia wyjścia:**
  - tryb: auto (bez przekodowania, jeśli się da) / tylko kopiowanie strumieni / zawsze przekoduj,
  - kontener: MP4, MKV, MOV, WebM,
  - kodek: H.264, H.265, AV1 (SVT-AV1), VP9,
  - akceleracja: CPU, VAAPI (Intel/AMD), NVENC (NVIDIA); dostępne opcje wykrywane są automatycznie,
  - rozdzielczość: jak pierwszy klip, największa, 4K/1440p/1080p/720p/480p albo własna; orientacja pozioma lub pionowa,
  - dopasowanie klipów o innych proporcjach: czarne pasy, **rozmyte tło** (dobre dla pionowych filmów z telefonu), przycięcie, rozciągnięcie,
  - FPS, szybkość kodowania, CRF/QP albo bitrate, dźwięk AAC/Opus/brak, bitrate audio, fade in/out.
- **Akcje w aplikacji Pliki** (prawy przycisk myszy):
  - „Połącz filmy z folderu…” na folderze,
  - „Połącz zaznaczone filmy…” na zaznaczonych filmach.

  Obie otwierają panel z wczytanym wyborem.
- **Kolejka zadań** z paskiem postępu, czasem do końca i anulowaniem. Po zakończeniu przychodzi powiadomienie Nextclouda z linkiem do folderu.
- Ostatnie ustawienia są zapamiętywane per użytkownik.
- Wynik nigdy nie nadpisuje istniejącego pliku: jeśli nazwa jest zajęta, dostaje dopisek ` (2)`.

## Instalacja na TrueNAS

### Wymagania

- Nextcloud 31 lub nowszy z zainstalowanym **AppAPI**.
- Skonfigurowany **deploy daemon** (*Ustawienia administracyjne → AppAPI*):
  - dla Nextclouda 32+ zalecany **HaRP** (kontener `nextcloud-appapi-harp`),
  - na starszych wersjach Docker Socket Proxy.

  Daemon musi mieć dostęp do Dockera na TrueNAS. Przycisk „Test deploy” w AppAPI powinien przejść na zielono.

### 1. Zbuduj i opublikuj obraz

AppAPI pobiera obraz z rejestru, więc najprościej użyć GitHub Container Registry:

```bash
# w appinfo/info.xml podmień CHANGE_ME na swój login GitHub
echo $GITHUB_TOKEN | docker login ghcr.io -u TWOJ_LOGIN --password-stdin
make push GH_USER=TWOJ_LOGIN
```

Po pierwszym pushu ustaw paczkę `video_merger` na GitHubie jako **public** (Package settings → Change visibility). Bez tego daemon nie pobierze obrazu bez logowania.

### 2. Zarejestruj aplikację

Nazwę daemona sprawdzisz poleceniem `occ app_api:daemon:list`. Nazwę kontenera Nextclouda na TrueNAS sprawdzisz przez `docker ps`.

```bash
make register NC_CONTAINER=<kontener-nextcloud> DAEMON=<nazwa-daemona>
```

Albo ręcznie:

```bash
docker cp appinfo/info.xml <kontener-nextcloud>:/tmp/vm.xml
docker exec -u www-data <kontener-nextcloud> php occ app_api:app:register video_merger <daemon> --info-xml /tmp/vm.xml --wait-finish
```

Po chwili w górnym menu pojawi się **Video Merger**.

### Akceleracja GPU (opcjonalnie)

- **NVIDIA:** ustaw w deploy daemonie *Compute device = CUDA*. Obraz ma ustawione `NVIDIA_DRIVER_CAPABILITIES=compute,video,utility`, więc NVENC powinien się pojawić na liście.
- **Intel/AMD iGPU (VAAPI):** kontener musi widzieć `/dev/dri/renderD128`. AppAPI udostępnia urządzenia tylko dla trybów CUDA/ROCm. Przy iGPU Intela może być potrzebne ręczne wdrożenie kontenera z `--device /dev/dri` (daemon `manual_install`).
- W panelu opcje niedostępne w danym kontenerze są wyszarzone. CPU działa zawsze.

## Konfiguracja (zmienne środowiskowe)

| Zmienna | Domyślnie | Opis |
|---|---|---|
| `VM_MAX_PARALLEL_JOBS` | `1` | Ile renderowań może iść równolegle |
| `FFMPEG_THREADS` | (wszystkie) | Limit wątków ffmpeg, żeby nie zająć całego NAS-a |
| `VM_WORK_DIR` | `$APP_PERSISTENT_STORAGE/work` | Katalog roboczy. Potrzebuje ~2× rozmiaru łączonych klipów |
| `VAAPI_DEVICE` | `/dev/dri/renderD128` | Urządzenie VAAPI |
| `VM_PROBE_PARALLEL` | `4` | Ile plików analizować naraz |

Zmienne podaje się przy rejestracji, np. `--env FFMPEG_THREADS=4`.

## Jak to działa

1. Panel (czysty JS, bez kroku budowania) gada z backendem przez proxy AppAPI: `/index.php/apps/app_api/proxy/video_merger/api/...`.
2. Analiza klipów to `ffprobe` czytający pliki bezpośrednio przez WebDAV z nagłówkami AppAPI, bez pobierania całych plików.
3. Po kliknięciu „Renderuj” zadanie trafia do kolejki. Klipy są pobierane do katalogu roboczego, potem:
   - jeśli parametry są identyczne i tryb na to pozwala: concat demuxer z `-c copy`,
   - w przeciwnym razie: `filter_complex` (scale/pad/blur, fps, resampling audio do 48 kHz stereo, cisza dla klipów bez dźwięku) i `concat` z wybranym enkoderem.
4. Wynik jest wysyłany do Nextclouda (upload chunkowany), a użytkownik dostaje powiadomienie.

## Struktura

```
appinfo/info.xml          manifest ExApp (trasy, obraz, zmienne)
ex_app/lib/main.py        FastAPI: API, rejestracja menu i akcji plików
ex_app/lib/jobs.py        kolejka zadań: pobieranie → ffmpeg → upload → powiadomienie
ex_app/lib/ffmpeg_tools.py  ffprobe, sprawdzanie zgodności, budowanie komend ffmpeg
ex_app/js/video_merger-main.js  panel UI
Dockerfile, start.sh, healthcheck.sh  obraz (ffmpeg + sterowniki VAAPI + frpc dla HaRP)
```

## Ograniczenia

- Do 500 klipów w jednym zadaniu.
- Zadania w toku nie przetrwają restartu kontenera: zostaną oznaczone jako przerwane.
- Pobieranie pojedynczego klipu nie da się przerwać w połowie. Anulowanie zadziała po jego zakończeniu.
