#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 INPUT_IMAGE OUTPUT_PNG [WIDTH HEIGHT]" >&2
  echo "Default size: 1080 1920" >&2
}

if (( $# < 2 || $# == 3 || $# > 4 )); then
  usage
  exit 2
fi

input=$1
output=$2
width=${3:-1080}
height=${4:-1920}

if [[ ! -f $input ]]; then
  echo "Input image not found: $input" >&2
  exit 2
fi
if [[ $input == "$output" ]]; then
  echo "Input and output must be different files" >&2
  exit 2
fi
if [[ -e $output ]]; then
  echo "Refusing to overwrite existing output: $output" >&2
  exit 3
fi
if [[ $output != *.png ]]; then
  echo "Output must use a .png extension" >&2
  exit 2
fi
if [[ ! $width =~ ^[0-9]+$ || ! $height =~ ^[0-9]+$ ]]; then
  echo "Width and height must be positive integers" >&2
  exit 2
fi

command -v ffprobe >/dev/null 2>&1 || {
  echo "ffprobe is required" >&2
  exit 127
}

mkdir -p "$(dirname "$output")"

if command -v magick >/dev/null 2>&1; then
  magick "$input" \
    -auto-orient \
    -resize "${width}x${height}^" \
    -gravity center \
    -extent "${width}x${height}" \
    -strip \
    "$output"
else
  command -v ffmpeg >/dev/null 2>&1 || {
    echo "ImageMagick or ffmpeg is required" >&2
    exit 127
  }
  ffmpeg -hide_banner -loglevel error \
    -i "$input" \
    -vf "scale=${width}:${height}:force_original_aspect_ratio=increase:flags=lanczos,crop=${width}:${height}" \
    -frames:v 1 \
    "$output"
fi

dimensions=$(ffprobe -v error -select_streams v:0 \
  -show_entries stream=width,height \
  -of csv=s=x:p=0 \
  "$output")

if [[ $dimensions != "${width}x${height}" ]]; then
  echo "Unexpected output dimensions: $dimensions" >&2
  exit 1
fi

printf 'Normalized cover: %s (%s)\n' "$output" "$dimensions"
