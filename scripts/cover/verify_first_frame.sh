#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: $0 SOURCE_VIDEO APPROVED_COVER PACKAGED_VIDEO QC_DIR" >&2
  echo "Optional env: COVER_SSIM_MIN=0.92 RESTORE_SSIM_MIN=0.95" >&2
}

if (( $# != 4 )); then
  usage
  exit 2
fi

source_video=$1
cover=$2
packaged_video=$3
qc_dir=$4
cover_ssim_min=${COVER_SSIM_MIN:-0.92}
restore_ssim_min=${RESTORE_SSIM_MIN:-0.95}

for command_name in ffmpeg ffprobe; do
  command -v "$command_name" >/dev/null 2>&1 || {
    echo "$command_name is required" >&2
    exit 127
  }
done

for input in "$source_video" "$cover" "$packaged_video"; do
  if [[ ! -f $input ]]; then
    echo "Input not found: $input" >&2
    exit 2
  fi
done

if [[ -d $qc_dir ]] && [[ -n $(find "$qc_dir" -mindepth 1 -maxdepth 1 -print -quit) ]]; then
  echo "Refusing to overwrite a non-empty QC directory: $qc_dir" >&2
  exit 3
fi
mkdir -p "$qc_dir"

probe_value() {
  local file=$1
  local field=$2
  ffprobe -v error -select_streams v:0 \
    -show_entries "stream=$field" \
    -of csv=p=0 \
    "$file" | head -n 1
}

source_width=$(probe_value "$source_video" width)
source_height=$(probe_value "$source_video" height)
source_fps=$(probe_value "$source_video" avg_frame_rate)
packaged_width=$(probe_value "$packaged_video" width)
packaged_height=$(probe_value "$packaged_video" height)
packaged_fps=$(probe_value "$packaged_video" avg_frame_rate)

if [[ "${source_width}x${source_height}" != "${packaged_width}x${packaged_height}" ]]; then
  echo "Source and packaged dimensions differ" >&2
  exit 1
fi
if [[ $source_fps != "$packaged_fps" ]]; then
  echo "Source and packaged frame rates differ: $source_fps vs $packaged_fps" >&2
  exit 1
fi

expected_encoded="$qc_dir/.expected_cover_encoded.mp4"
ffmpeg -hide_banner -loglevel error \
  -loop 1 \
  -framerate "$source_fps" \
  -i "$cover" \
  -vf "scale=${source_width}:${source_height}:force_original_aspect_ratio=increase:flags=lanczos,crop=${source_width}:${source_height}" \
  -frames:v 1 \
  -c:v libx264 \
  -profile:v high \
  -preset "${COVER_PRESET:-medium}" \
  -crf "${COVER_CRF:-18}" \
  -pix_fmt yuv420p \
  "$expected_encoded"

ffmpeg -hide_banner -loglevel error \
  -i "$expected_encoded" \
  -frames:v 1 \
  "$qc_dir/expected_cover.png"
rm -f -- "$expected_encoded"

ffmpeg -hide_banner -loglevel error \
  -i "$packaged_video" \
  -vf "select='lte(n,2)'" \
  -vsync 0 \
  "$qc_dir/frame_%02d.png"

ffmpeg -hide_banner -loglevel error \
  -i "$source_video" \
  -vf "select='eq(n,1)'" \
  -vsync 0 \
  -frames:v 1 \
  "$qc_dir/source_frame_02.png"

frame_count=$(find "$qc_dir" -maxdepth 1 -type f -name 'frame_*.png' | wc -l | tr -d ' ')
if [[ $frame_count != 3 ]]; then
  echo "Expected three packaged frames, found: $frame_count" >&2
  exit 1
fi

measure_ssim() {
  local left=$1
  local right=$2
  local log_file
  local score
  log_file=$(mktemp)
  ffmpeg -hide_banner -i "$left" -i "$right" \
    -lavfi ssim \
    -f null - \
    >/dev/null 2>"$log_file"
  score=$(sed -n 's/.*All:\([0-9.]*\).*/\1/p' "$log_file" | tail -n 1)
  rm -f -- "$log_file"
  if [[ -z $score ]]; then
    echo "Could not measure SSIM for $left and $right" >&2
    return 1
  fi
  printf '%s' "$score"
}

score_at_least() {
  local score=$1
  local minimum=$2
  awk -v score="$score" -v minimum="$minimum" \
    'BEGIN { exit !(score + 0 >= minimum + 0) }'
}

cover_ssim=$(measure_ssim "$qc_dir/expected_cover.png" "$qc_dir/frame_01.png")
restore_ssim=$(measure_ssim "$qc_dir/source_frame_02.png" "$qc_dir/frame_02.png")

if ! score_at_least "$cover_ssim" "$cover_ssim_min"; then
  echo "First frame does not match the approved cover closely enough: $cover_ssim" >&2
  exit 1
fi
if ! score_at_least "$restore_ssim" "$restore_ssim_min"; then
  echo "Second frame does not restore the source closely enough: $restore_ssim" >&2
  exit 1
fi

source_audio_count=$(ffprobe -v error -select_streams a \
  -show_entries stream=index -of csv=p=0 "$source_video" | wc -l | tr -d ' ')
packaged_audio_count=$(ffprobe -v error -select_streams a \
  -show_entries stream=index -of csv=p=0 "$packaged_video" | wc -l | tr -d ' ')

source_audio_hash=none
packaged_audio_hash=none
audio_status=no-audio
if (( source_audio_count > 0 )); then
  if (( packaged_audio_count == 0 )); then
    echo "Packaged video lost the source audio stream" >&2
    exit 1
  fi
  source_audio_hash=$(ffmpeg -v error -i "$source_video" \
    -map 0:a:0 -c:a copy -f hash -hash sha256 - | sed 's/^SHA256=//')
  packaged_audio_hash=$(ffmpeg -v error -i "$packaged_video" \
    -map 0:a:0 -c:a copy -f hash -hash sha256 - | sed 's/^SHA256=//')
  if [[ $source_audio_hash != "$packaged_audio_hash" ]]; then
    echo "Packaged audio hash differs from the source" >&2
    exit 1
  fi
  audio_status=stream-copy-match
fi

source_frames=$(ffprobe -v error -count_frames -select_streams v:0 \
  -show_entries stream=nb_read_frames -of csv=p=0 "$source_video" | head -n 1)
packaged_frames=$(ffprobe -v error -count_frames -select_streams v:0 \
  -show_entries stream=nb_read_frames -of csv=p=0 "$packaged_video" | head -n 1)

if [[ $source_frames =~ ^[0-9]+$ && $packaged_frames =~ ^[0-9]+$ && $source_frames != "$packaged_frames" ]]; then
  echo "Source and packaged frame counts differ: $source_frames vs $packaged_frames" >&2
  exit 1
fi

ffmpeg -v error -i "$packaged_video" -f null -

ffmpeg -hide_banner -loglevel error \
  -framerate 1 \
  -pattern_type glob \
  -i "$qc_dir/frame_*.png" \
  -vf "scale=270:-2:flags=lanczos,tile=layout=3x1:nb_frames=3:padding=8:margin=8:color=black" \
  -frames:v 1 \
  -q:v 2 \
  "$qc_dir/first_three_contact_sheet.jpg"

{
  echo "status=pass"
  echo "dimensions=${packaged_width}x${packaged_height}"
  echo "frame_rate=$packaged_fps"
  echo "source_frames=$source_frames"
  echo "packaged_frames=$packaged_frames"
  echo "cover_ssim=$cover_ssim"
  echo "cover_ssim_min=$cover_ssim_min"
  echo "restore_ssim=$restore_ssim"
  echo "restore_ssim_min=$restore_ssim_min"
  echo "audio_status=$audio_status"
  echo "source_audio_sha256=$source_audio_hash"
  echo "packaged_audio_sha256=$packaged_audio_hash"
  echo "decode=pass"
} > "$qc_dir/report.txt"

printf 'Verification passed: %s\n' "$qc_dir/report.txt"
printf 'First-frame SSIM %s; second-frame restore SSIM %s; audio %s\n' \
  "$cover_ssim" "$restore_ssim" "$audio_status"
