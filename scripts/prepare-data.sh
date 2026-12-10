#!/usr/bin/env bash
# Download the map and the timetable and build the routing data.
#   ./scripts/prepare-data.sh            first run, or to rebuild
#   REFRESH_GTFS=1 ./scripts/prepare-data.sh   also fetch a fresh GTFS feed
#   SKIP_OSRM=1 ./scripts/prepare-data.sh      rebuild only the transit graph
# Needs Docker, ~13 GB free RAM for the OpenTripPlanner build (set OTP_BUILD_HEAP
# to change the Java heap, default -Xmx12g), and ~5 GB disk.
set -euo pipefail
cd "$(dirname "$0")/.."

OSRM_IMAGE=ghcr.io/project-osrm/osrm-backend:v5.27.1
OTP_IMAGE=opentripplanner/opentripplanner:2.6.0
PBF_URL=https://download.geofabrik.de/asia/israel-and-palestine-latest.osm.pbf
# Same extract, mirrored by OpenStreetMap France; used if Geofabrik fails.
PBF_MIRROR=https://download.openstreetmap.fr/extracts/asia/israel_and_palestine.osm.pbf
GTFS_URL=https://gtfs.mot.gov.il/gtfsfiles/israel-public-transportation.zip
PBF=data/israel-and-palestine-latest.osm.pbf
GTFS=data/israel-gtfs.zip

mkdir -p data/osrm data/otp data/cache

if [ ! -s "$PBF" ]; then
  echo "Downloading OpenStreetMap extract..."
  curl -fL --retry 3 -C - -o "$PBF" "$PBF_URL" || { rm -f "$PBF"; curl -fL --retry 3 -o "$PBF" "$PBF_MIRROR"; }
fi
if [ ! -s "$GTFS" ] || [ "${REFRESH_GTFS:-0}" = "1" ]; then
  echo "Downloading GTFS feed from the Ministry of Transport..."
  curl -fL --retry 3 -o "$GTFS.part" "$GTFS_URL" && mv "$GTFS.part" "$GTFS"
fi

if [ "${SKIP_OSRM:-0}" != "1" ]; then
echo "Building OSRM car routing data..."
cp "$PBF" data/osrm/israel.osm.pbf
docker run --rm -v "$PWD/data/osrm:/data" "$OSRM_IMAGE" osrm-extract -p /opt/car.lua /data/israel.osm.pbf
docker run --rm -v "$PWD/data/osrm:/data" "$OSRM_IMAGE" osrm-partition /data/israel.osrm
docker run --rm -v "$PWD/data/osrm:/data" "$OSRM_IMAGE" osrm-customize /data/israel.osrm
rm data/osrm/israel.osm.pbf
fi

echo "Building OpenTripPlanner graph..."
cp otp/*.json data/otp/
cp "$PBF" data/otp/
python3 scripts/fix_gtfs.py "$GTFS" data/otp/israel-gtfs.zip
docker run --rm -e JAVA_OPTS="${OTP_BUILD_HEAP:--Xmx12g}" -v "$PWD/data/otp:/var/opentripplanner" "$OTP_IMAGE" --build --save

echo "Done. Start everything with: docker compose up -d"
