#!/usr/bin/env bash
# Builds the OSRM road graph the fuel-dispatch world routes on, once: Geofabrik's North Carolina extract (OpenStreetMap,
# ODbL), clipped to central North Carolina, preprocessed with OSRM's car profile (MLD) into
# ${OUT:-~/.cache/ops-world/osrm/nc-piedmont}. Needs Docker, osmium-tool, about 8 GB of memory and 3 GB of disk at the
# peak (run it on a bigger machine and copy the folder over if this one is small); the result is about 1.5 GB.
#   scripts/prepare-osrm.sh            # then the parts start ghcr.io/project-osrm/osrm-backend:v5.27.1 on it
set -euo pipefail
OUT=${OUT:-$HOME/.cache/ops-world/osrm/nc-piedmont}
WORK=${WORK:-$(mktemp -d)}
BBOX=-81.4,34.8,-77.9,36.4
IMG=ghcr.io/project-osrm/osrm-backend:v5.27.1
URL=https://download.geofabrik.de/north-america/us/north-carolina-latest.osm.pbf
mkdir -p "$OUT"
cd "$WORK"
SRC=$(curl -sIL "$URL" | awk 'tolower($1)=="location:"{l=$2} END{gsub("\r","",l); print l}')
curl -sL -o nc.osm.pbf "$URL"
SHA=$(sha256sum nc.osm.pbf | cut -d' ' -f1)
STAMP=$(osmium fileinfo nc.osm.pbf -e -g header.option.osmosis_replication_timestamp || echo unknown)
osmium extract -b "$BBOX" nc.osm.pbf -o piedmont.osm.pbf --overwrite
docker run --rm -u "$(id -u):$(id -g)" -v "$WORK:/data" "$IMG" osrm-extract -p /opt/car.lua /data/piedmont.osm.pbf
docker run --rm -u "$(id -u):$(id -g)" -v "$WORK:/data" "$IMG" osrm-partition /data/piedmont.osrm
docker run --rm -u "$(id -u):$(id -g)" -v "$WORK:/data" "$IMG" osrm-customize /data/piedmont.osrm
mv piedmont.osrm* "$OUT/"
cat > "$OUT/graph.json" <<JSON
{"source": "${SRC:-$URL}", "source_sha256": "$SHA", "osm_replication_timestamp": "$STAMP",
 "bbox": "$BBOX", "profile": "car.lua (osrm-backend v5.27.1)", "algorithm": "mld",
 "licence": "OpenStreetMap data (c) OpenStreetMap contributors, ODbL 1.0"}
JSON
echo "OSRM graph in $OUT"
