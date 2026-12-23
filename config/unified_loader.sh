#!/usr/bin/env bash
# Sleek minimalist startup loader with progressive live status for Unified CLI

STAGES=(
  "Connecting to Unified Hub..."
  "Verifying session & quota..."
  "Initializing multi-brain router..."
  "Loading local MCP tools..."
  "Syncing workspace context..."
  "Engine ready — starting CLI..."
)

SPINNER=( "⠋" "⠙" "⠹" "⠸" "⠼" "⠴" "⠦" "⠧" "⠇" "⠏" )

get_cols() {
  local c=""
  if [ -r /dev/tty ]; then
    c=$(stty size </dev/tty 2>/dev/null | awk '{print $2}')
  fi
  if [[ ! "$c" =~ ^[0-9]+$ ]] || (( c < 1 )); then
    c=$(tput cols 2>/dev/null || echo "${COLUMNS:-50}")
  fi
  [[ "$c" =~ ^[0-9]+$ ]] || c=50
  (( c < 24 )) && c=24
  printf '%s' "$c"
}

cleanup() {
  trap - TERM INT EXIT
  printf '\r\033[2K\n\r\033[2K\033[1A\r\033[?7h\033[?25h'
  exit 0
}
trap cleanup TERM INT EXIT

# Disable auto-wrap + hide cursor for crisp zero-flicker rendering
printf '\033[?7l\033[?25l'

steps=180
stage_count=${#STAGES[@]}
for (( i=0; i<steps; i++ )); do
  cols=$(get_cols)
  rail_len=$(( cols - 2 ))
  (( rail_len > 42 )) && rail_len=42
  (( rail_len < 12 )) && rail_len=12

  sp="${SPINNER[$(( i % ${#SPINNER[@]} ))]}"

  # Progress through boot stages (~0.9s each)
  stage_idx=$(( i / 15 ))
  (( stage_idx >= stage_count )) && stage_idx=$(( stage_count - 1 ))
  msg="${STAGES[$stage_idx]}"

  # Smooth sliding shimmer beam on a hairline rail (─ / ━)
  beam_pos=$(( i % (rail_len + 6) - 3 ))
  rail=""
  for (( b=0; b<rail_len; b++ )); do
    dist=$(( b - beam_pos ))
    (( dist < 0 )) && dist=$(( -dist ))
    if (( dist == 0 )); then
      rail+='\033[38;5;51m━\033[0m'
    elif (( dist == 1 )); then
      rail+='\033[38;5;141m━\033[0m'
    elif (( dist == 2 )); then
      rail+='\033[38;5;61m─\033[0m'
    else
      rail+='\033[38;5;238m─\033[0m'
    fi
  done

  max_msg=$(( cols - 16 ))
  (( max_msg < 6 )) && max_msg=6
  shown="${msg:0:max_msg}"

  # Line 1: ◆ Unified  ⠋ [stage/total] Status message
  # Line 2: subtle sliding cyan/violet hairline rail
  printf '\r\033[2K\033[1;38;5;51m◆\033[0m \033[1;38;5;255mUnified\033[0m \033[38;5;141m%s\033[0m \033[38;5;242m[%d/%d]\033[0m \033[38;5;250m%s\033[0m\n\r\033[2K%b\033[1A' \
    "$sp" "$(( stage_idx + 1 ))" "$stage_count" "$shown" "$rail"
  sleep 0.06
done
