#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 SOURCE_VIDEO APPROVED_COVER OUTPUT_MP4" >&2
  echo "Optional env: COVER_CRF=18 COVER_PRESET=medium" >&2
}

if (( $# != 3 )); then
  usage
  exit 2
fi

source_video=$1
cover=$2
output=$3
crf=${COVER_CRF:-18}
preset=${COVER_PRESET:-medium}

for command_name in ffmpeg ffprobe; do
  command -v "$command_name" >/dev/null 2>&1 || {
    echo "$command_name is required" >&2
    exit 127
  }
done

if [[ ! -f $source_video ]]; then
  echo "Source video not found: $source_video" >&2
  exit 2
fi
if [[ ! -f $cover ]]; then
  echo "Approved cover not found: $cover" >&2
  exit 2
fi
if [[ -e $output ]]; then
  echo "Refusing to overwrite existing output: $output" >&2
  exit 3
fi
if [[ $output != *.mp4 ]]; then
  echo "Output must use a .mp4 extension" >&2
  exit 2
fi

width=$(ffprobe -v error -select_streams v:0 \
  -show_entries stream=width -of csv=p=0 "$source_video" | head -n 1)
height=$(ffprobe -v error -select_streams v:0 \
  -show_entries stream=height -of csv=p=0 "$source_video" | head -n 1)
fps=$(ffprobe -v error -select_streams v:0 \
  -show_entries stream=avg_frame_rate -of csv=p=0 "$source_video" | head -n 1)

if [[ -z $width || -z $height || -z $fps || $fps == 0/0 ]]; then
  echo "Could not determine source dimensions or frame rate" >&2
  exit 1
fi

mkdir -p "$(dirname "$output")"
temporary="${output}.partial.$$.mp4"
cleanup() {
  rm -f -- "$temporary"
}
trap cleanup EXIT

filter="[0:v]scale=${width}:${height}:force_original_aspect_ratio=increase:flags=lanczos,crop=${width}:${height},setsar=1,setpts=PTS-STARTPTS[cover];[1:v:0]setpts=PTS-STARTPTS[base];[base][cover]overlay=eof_action=repeat:shortest=1:enable='eq(n,0)'[video]"

ffmpeg -hide_banner -loglevel error \
  -loop 1 \
  -framerate "$fps" \
  -i "$cover" \
  -i "$source_video" \
  -filter_complex "$filter" \
  -map "[video]" \
  -map 1:a? \
  -c:v libx264 \
  -profile:v high \
  -preset "$preset" \
  -crf "$crf" \
  -pix_fmt yuv420p \
  -r "$fps" \
  -c:a copy \
  -movflags +faststart \
  "$temporary"

mv -- "$temporary" "$output"
trap - EXIT

printf 'Packaged first-frame cover: %s\n' "$output"
printf 'Video: %sx%s at %s fps; audio stream copied when present\n' "$width" "$height" "$fps"
