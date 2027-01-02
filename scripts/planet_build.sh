#!/usr/bin/env bash
# Build the world drive-time graph on a rented Linux server (see
# docs/world-graph-plan.md and docs/drive-time-graph.md "Rebuilding the world").
#
# Needs: Ubuntu 24.04, >= 128GB RAM recommended (64GB minimum), >= 350GB free
# disk under $WORK. Run inside tmux - it takes most of a day:
#
#   tmux new -s build
#   git clone https://github.com/nick-knudsen/fledgling && cd fledgling
#   # copy hotspots.duckdb here first (see the runbook)
#   scripts/planet_build.sh                          # planet
#   SOURCE_URL=https://download.geofabrik.de/europe-latest.osm.pbf \
#     OUT_NAME=drivegraph-europe scripts/planet_build.sh   # dry run
#
# Every step skips itself if its output already exists, so the script can be
# re-run after an interruption.
set -euo pipefail

SOURCE_URL=${SOURCE_URL:-https://ftp.osuosl.org/pub/openstreetmap/pbf/planet-latest.osm.pbf}
OUT_NAME=${OUT_NAME:-drivegraph-world}
WORK=${WORK:-/build}
HOTSPOTS_DB=${HOTSPOTS_DB:-$PWD/hotspots.duckdb}
MODEL=${MODEL:-$PWD/scripts/drive_models/world.json}
NE_URL=https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson/ne_10m_admin_0_countries.geojson
REPO=$PWD
# Large arrays always mmapped, so memory freed between build steps goes back to the OS.
export MALLOC_MMAP_THRESHOLD_=1048576

log() { echo "[$(date -u +%H:%M:%S)] $*"; }
[ -f "$HOTSPOTS_DB" ] || { echo "missing $HOTSPOTS_DB (see the runbook)"; exit 1; }
mkdir -p "$WORK"
SRC="$WORK/$(basename "$SOURCE_URL")"

log "installing tools"
if ! command -v osmium >/dev/null || ! command -v aria2c >/dev/null; then
  apt-get update -q && apt-get install -yq osmium-tool aria2 rsync
fi
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"

if [ ! -f "$SRC.ok" ]; then
  log "downloading $SOURCE_URL"
  aria2c -x 8 -s 8 -c -d "$WORK" -o "$(basename "$SRC")" "$SOURCE_URL"
  curl -fsSL -o "$SRC.md5" "$SOURCE_URL.md5"
  (cd "$WORK" && md5sum -c "$(basename "$SRC").md5")
  touch "$SRC.ok"
fi

if [ ! -f "$WORK/roads.osm.pbf" ]; then
  log "filtering to roads and ferries"
  osmium tags-filter -o "$WORK/roads.osm.pbf.part" "$SRC" w/highway w/route=ferry -f pbf
  mv "$WORK/roads.osm.pbf.part" "$WORK/roads.osm.pbf"
fi

if [ ! -f "$WORK/roads-loc.osm.pbf" ]; then
  log "embedding node locations"
  # dense_file_array: planet node ids are dense enough that this beats sparse.
  osmium add-locations-to-ways -i "dense_file_array,$WORK/nodes.idx" \
    -o "$WORK/roads-loc.osm.pbf.part" -f pbf "$WORK/roads.osm.pbf"
  rm -f "$WORK/nodes.idx"
  mv "$WORK/roads-loc.osm.pbf.part" "$WORK/roads-loc.osm.pbf"
fi

[ -f "$WORK/countries.geojson" ] || curl -fsSL -o "$WORK/countries.geojson" "$NE_URL"

if [ ! -f "$WORK/$OUT_NAME/meta.json" ]; then
  log "building the graph"
  cd "$REPO"
  /usr/bin/time -v uv run --group graph-build python -u scripts/build_drive_graph.py \
    --no-shortcuts --model "$MODEL" --countries "$WORK/countries.geojson" \
    "$WORK/roads-loc.osm.pbf" "$HOTSPOTS_DB" "$WORK/$OUT_NAME" 2>&1 | tee "$WORK/build.log"
fi

# A step of its own, so that a re-run picks it up if only this one failed.
if [ ! -f "$WORK/$OUT_NAME/shortcuts/done.json" ]; then
  log "preparing the road shortcuts"
  cd "$REPO"
  /usr/bin/time -v uv run --group graph-build python -u scripts/prepare_shortcuts.py \
    "$WORK/$OUT_NAME" 2>&1 | tee "$WORK/shortcuts.log"
fi

log "done:"
du -sh "$WORK/$OUT_NAME" "$WORK/$OUT_NAME-build-artifacts"
grep -E "pass|graph:|components|wrote|Maximum resident" "$WORK/build.log" || true
grep "Maximum resident" "$WORK/shortcuts.log" || true
cat <<EOF

Next (see the runbook):
  rsync -av --delete $WORK/$OUT_NAME/ root@<vps>:/opt/fledgling/data/$OUT_NAME/
  and copy $WORK/$OUT_NAME-build-artifacts somewhere durable before deleting this server.
EOF
