# SmogWatch Punjab v2 - install

1. Copy everything from this folder into your project (it replaces docs/index.html, docs/style.css and adds docs/app.js, lib.js, i18n.js, sw.js, manifest, icons; adds scripts/build_stations.py and scripts/telegram_alert.py).
2. Workflows: if you already have .github/workflows/update.yml, do NOT overwrite it - add the "Build sensor layer" step from the included update.yml after your main pipeline step. Add alert.yml as is.
3. Telegram alert (optional): in Telegram talk to @BotFather -> /newbot -> copy the token. Send any message to your bot, then open https://api.telegram.org/bot<TOKEN>/getUpdates and copy chat.id. In GitHub: Settings -> Secrets -> Actions -> add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
4. Test locally: python -m http.server 8000 --directory docs ; test alert text: python scripts/telegram_alert.py --dry-run
5. Commit and push. After the first hourly run docs/data/stations.json appears and the Sensors layer fills in.

## Update 3: PM2.5 surface, district map and exposure

New files: scripts/build_surface.py, scripts/build_static_layers.py, .github/workflows/build_static.yml. Changed: docs/app.js, lib.js, i18n.js, index.html, style.css.

1. Copy the files into your project (same as before; do NOT overwrite your own update.yml).
2. requirements.txt must contain: numpy, scipy (shapely you already have).
3. In your own update.yml add this step after "Build sensor layer" and before "Commit data":
       - name: Build surface and exposure
         continue-on-error: true
         run: python scripts/build_surface.py
4. Build the static layers ONCE (district boundaries + WorldPop population). Easiest: commit and push, then on GitHub open Actions -> "Build static map layers" -> Run workflow. It commits docs/data/districts.geojson and data_static/static_grid.npz. (Locally instead: pip install numpy requests shapely rasterio; python scripts/build_static_layers.py. If a download is blocked it tells you which file to fetch by hand; pass it with --adm1 / --adm2 / --pop-tif.)
5. Read the log of that run: it prints how many districts it found (expect about 36 to 41) and the total population (Punjab is about 127 million). If either looks wrong, send me the log.
6. After the next hourly run, docs/data/surface.json and districts_aqi.json appear. The site then shows the "PM2.5 map" and "Districts" chips and the "Exposure" tab. Until then nothing changes.

Method: inverse-distance interpolation (10 nearest points, power 2, 200 km radius) of sensors + cities; modelled-city values weigh 0.4; a sensor that disagrees wildly with its neighbours is down-weighted. Quality is reported by leave-one-out cross-validation (shown in the Exposure tab). Faded areas are more than 30 km from a real measurement. Population is WorldPop 2020 (modelled). "Exposed" = people in cells with AQI 151 or higher.
