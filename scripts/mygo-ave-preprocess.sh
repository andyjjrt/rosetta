#!/usr/bin/env bash
# Download MyGO episode videos and the scene index into mygo-ave-video/.
set -Eeuo pipefail

missing_programs=()
for program in yt-dlp ffmpeg wget; do
  if ! command -v "$program" >/dev/null 2>&1; then
    missing_programs+=("$program")
  fi
done
if (( ${#missing_programs[@]} > 0 )); then
  printf 'Missing required program(s): %s\n' "${missing_programs[*]}" >&2
  printf 'Install them and run this script again.\n' >&2
  exit 1
fi

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
REPO_ROOT=$(cd -- "${SCRIPT_DIR}/.." && pwd -P)
WORK_DIR="${REPO_ROOT}/mygo-ave-video"
DATA_URL="https://raw.githubusercontent.com/Its-MyPic/Its-MyPicDB/refs/heads/json/data.json"

mkdir -p -- "$WORK_DIR"
cd -- "$WORK_DIR" || exit 1

current_tmp_dir=""
current_tmp_file=""
cleanup() {
  if [[ -n "$current_tmp_dir" ]]; then
    rm -rf -- "$current_tmp_dir"
  fi
  if [[ -n "$current_tmp_file" ]]; then
    rm -f -- "$current_tmp_file"
  fi
}
trap cleanup EXIT

my_array=(
  "https://youtu.be/WOrYBIYIwyk::1::1-3"
  "https://youtu.be/ijdspfPMzYc::1::4"
  "https://youtu.be/zfA0zRAkAdk::1::5"
  "https://youtu.be/UwgyEoB9vU8::1::6"
  "https://youtu.be/rlY2b3TIYPs::1::7"
  "https://youtu.be/mfboDpl88QY::1::8"
  "https://youtu.be/ySjYENzyZmY::1::9"
  "https://youtu.be/bLWDIYpGcEI::1::10"
  "https://youtu.be/gAFDVnhX24o::1::11"
  "https://youtu.be/wei3payuSi8::1::12"
  "https://youtu.be/uQ3_PvPCNnI::1::13"
  "https://youtu.be/dxmmSFQxWzM::2::1"
  "https://youtu.be/Bzl61esi4qc::2::2"
  "https://youtu.be/HagaJboujK4::2::3"
  "https://youtu.be/Z6cOxtDsfNU::2::4"
  "https://youtu.be/7D2uGv7aprQ::2::5"
  "https://youtu.be/jQraN1emvLQ::2::6"
  "https://youtu.be/RONGNWb7OpQ::2::7"
  "https://youtu.be/uh9jUhVTS28::2::8"
  "https://youtu.be/pGrI6hk0vBg::2::9"
  "https://youtu.be/m9cjOcCKIyQ::2::10"
  "https://youtu.be/Cfm8TWGkvYQ::2::11"
  "https://youtu.be/UtSEFdDZZLw::2::12"
  "https://youtu.be/3LLj3fTpRoM::2::13"
)

download_episode() {
  local url=$1
  local season=$2
  local episode=$3
  local filename="${season}-${episode}.mp4"
  if [[ -f "$filename" ]]; then
    printf 'Keeping existing %s\n' "$filename"
    return 0
  fi

  local tmpdir
  if ! tmpdir=$(mktemp -d "${WORK_DIR}/.mygo-${season}-${episode}.XXXXXX"); then
    printf 'Could not create a temporary directory for %s\n' "$filename" >&2
    return 1
  fi
  current_tmp_dir=$tmpdir

  local source="${tmpdir}/source.mp4"
  local result=0
  printf 'Downloading %s\n' "$filename"
  if ! yt-dlp "$url" -S res,ext:mp4:m4a --recode mp4 -o "$source"; then
    printf 'Download failed for %s\n' "$filename" >&2
    result=1
  elif [[ ! -s "$source" ]]; then
    printf 'Download produced an empty %s\n' "$filename" >&2
    result=1
  elif [[ -f "$filename" ]]; then
    printf 'Keeping existing %s\n' "$filename"
  elif ! mv -n -- "$source" "$filename"; then
    printf 'Could not move the download into %s\n' "$filename" >&2
    result=1
  else
    printf 'Finished %s\n' "$filename"
  fi

  rm -rf -- "$tmpdir"
  current_tmp_dir=""
  return "$result"
}

split_segment() {
  local source=$1
  local start=$2
  local end=$3
  local target=$4
  local tmpdir=$5

  if [[ -f "$target" ]]; then
    printf 'Keeping existing %s\n' "$target"
    return 0
  fi

  local temp_out="${tmpdir}/${target}"
  local -a args=(
    ffmpeg
    -hide_banner
    -loglevel
    error
    -nostdin
    -i
    "$source"
    -ss
    "$start"
  )
  if [[ -n "$end" ]]; then
    args+=(-to "$end")
  fi
  args+=(-c copy "$temp_out")

  if ! "${args[@]}"; then
    printf 'Split failed for %s\n' "$target" >&2
    return 1
  fi
  if [[ ! -s "$temp_out" ]]; then
    printf 'Split produced an empty %s\n' "$target" >&2
    return 1
  fi

  if [[ -f "$target" ]]; then
    printf 'Keeping existing %s\n' "$target"
    return 0
  fi
  if ! mv -n -- "$temp_out" "$target"; then
    printf 'Could not move the split into %s\n' "$target" >&2
    return 1
  fi
  printf 'Finished %s\n' "$target"
}

download_episodes_one_to_three() {
  local url=$1
  local all_present=1
  local target

  for target in 1-1.mp4 1-2.mp4 1-3.mp4; do
    if [[ ! -f "$target" ]]; then
      all_present=0
    fi
  done
  if (( all_present == 1 )); then
    printf 'Keeping existing 1-1.mp4, 1-2.mp4, 1-3.mp4\n'
    return 0
  fi

  local tmpdir
  if ! tmpdir=$(mktemp -d "${WORK_DIR}/.mygo-1-3.XXXXXX"); then
    printf 'Could not create a temporary directory for episodes 1-3\n' >&2
    return 1
  fi
  current_tmp_dir=$tmpdir

  local source="${tmpdir}/source.mp4"
  local result=0
  printf 'Downloading episodes 1-3\n'
  if ! yt-dlp "$url" -S res,ext:mp4:m4a --recode mp4 -o "$source"; then
    printf 'Download failed for episodes 1-3\n' >&2
    result=1
  elif [[ ! -s "$source" ]]; then
    printf 'Download produced an empty episodes 1-3 source\n' >&2
    result=1
  else
    split_segment "$source" "00:00:00" "00:23:50" "1-1.mp4" "$tmpdir" || result=1
    split_segment "$source" "00:23:50" "00:47:30" "1-2.mp4" "$tmpdir" || result=1
    split_segment "$source" "00:47:30" "" "1-3.mp4" "$tmpdir" || result=1
  fi

  rm -rf -- "$tmpdir"
  current_tmp_dir=""
  return "$result"
}

download_data() {
  local tmp
  if ! tmp=$(mktemp "${WORK_DIR}/.data.XXXXXX.json"); then
    printf 'Could not create a temporary file for data.json\n' >&2
    return 1
  fi
  current_tmp_file=$tmp

  printf 'Downloading data.json\n'
  if ! wget -O "$tmp" "$DATA_URL"; then
    printf 'Download failed for data.json\n' >&2
    rm -f -- "$tmp"
    current_tmp_file=""
    return 1
  fi
  if [[ ! -s "$tmp" ]]; then
    printf 'Download produced an empty data.json\n' >&2
    rm -f -- "$tmp"
    current_tmp_file=""
    return 1
  fi
  if ! mv -- "$tmp" "data.json"; then
    printf 'Could not move the download into data.json\n' >&2
    rm -f -- "$tmp"
    current_tmp_file=""
    return 1
  fi

  current_tmp_file=""
  printf 'Finished data.json\n'
}

failures=()
for item in "${my_array[@]}"; do
  url=${item%%::*}
  rest=${item#*::}
  season=${rest%%::*}
  episode=${rest#*::}

  if [[ "$season" == "1" && "$episode" == "1-3" ]]; then
    if ! download_episodes_one_to_three "$url"; then
      failures+=("1-1.mp4/1-2.mp4/1-3.mp4")
    fi
  else
    if ! download_episode "$url" "$season" "$episode"; then
      failures+=("${season}-${episode}.mp4")
    fi
  fi
done

if ! download_data; then
  failures+=("data.json")
fi

if (( ${#failures[@]} > 0 )); then
  printf 'Failed: %s\n' "${failures[*]}" >&2
  exit 1
fi

printf 'Download process completed!\n'
