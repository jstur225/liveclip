#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 INPUT_VIDEO OUTPUT_DIR TIME [TIME ...]" >&2
  echo "Example: $0 clean.mp4 work/sources 1.5 12.8 24.0 30.5" >&2
}

if (( $# < 3 )); then
  usage
  exit 2
fi

video=$1
output_dir=$2
shift 2

command -v ffmpeg >/dev/null 2>&1 || {
  echo "ffmpeg is required" >&2
  exit 127
}

if [[ ! -f $video ]]; then
  echo "Input video not found: $video" >&2
  exit 2
fi

mkdir -p "$output_dir"

if compgen -G "$output_dir/source_*.jpg" >/dev/null || [[ -e $output_dir/source_contact_sheet.jpg ]]; then
  echo "Refusing to overwrite existing source frames in: $output_dir" >&2
  exit 3
fi

index=1
for timestamp in "$@"; do
  safe_time=$(printf '%s' "$timestamp" | tr ':/' '--' | tr -cd '[:alnum:]._-')
  target=$(printf '%s/source_%02d_%s.jpg' "$output_dir" "$index" "$safe_time")

  ffmpeg -hide_banner -loglevel error \
    -ss "$timestamp" \
    -i "$video" \
    -map 0:v:0 \
    -frames:v 1 \
    -vf "scale='min(1080,iw)':-2:flags=lanczos" \
    -q:v 2 \
    "$target"

  printf 'Extracted %s at %s\n' "$target" "$timestamp"
  index=$((index + 1))
done

count=$#
if (( count == 1 )); then
  columns=1
elif (( count <= 4 )); then
  columns=2
else
  columns=3
fi
rows=$(((count + columns - 1) / columns))
contact_sheet="$output_dir/source_contact_sheet.jpg"

ffmpeg -hide_banner -loglevel error \
  -framerate 1 \
  -pattern_type glob \
  -i "$output_dir/source_*.jpg" \
  -vf "scale=360:-2:flags=lanczos,tile=layout=${columns}x${rows}:nb_frames=${count}:padding=12:margin=12:color=black" \
  -frames:v 1 \
  -q:v 2 \
  "$contact_sheet"

printf 'Created %s from %d source frames\n' "$contact_sheet" "$count"
