#!/usr/bin/env bash
# Fast single-line-safe Hinglish attitude loader for Unified CLI

QUOTES=(
  "System on ho raha hai... duniya ko dekhne de kaun aaya hai."
  "Boss mode loading... bakwaas nahi, sirf kaam."
  "Rupesh ka Unified AI jag raha hai... tayyar ho jao."
  "Rocket fuel bhar raha hai... 3 second me game over."
  "Itna attitude server bhi handle nahi kar pa raha..."
  "Code, dimaag aur swag - sab ek saath boot ho raha hai."
  "Engine garam ho raha hai... ab sirf dhamaka hoga."
  "High IQ loading... normal log thoda wait karein."
  "Ab scene badlega... Unified entry maar raha hai."
  "Shortcut nahi, seedha domination boot ho raha hai."
  "Chhote dimaag hang honge... bada engine start ho raha hai."
  "Copy-paste nahi, original firepower load ho rahi hai."
  "Speed, style aur precision - teeno full throttle pe hain."
  "Aaj sirf results bolenge... noise off, Unified on."
  "Termux ka asli raja jaag gaya... commands ready rakho."
  "Jo kal impossible tha, wo aaj 10 second me done hoga."
)

idx=$(( RANDOM % ${#QUOTES[@]} ))
msg="${QUOTES[$idx]}"
msg_len=${#msg}

get_cols() {
  local c=""
  if [ -r /dev/tty ]; then
    c=$(stty size </dev/tty 2>/dev/null | awk '{print $2}')
  fi
  if [[ ! "$c" =~ ^[0-9]+$ ]] || (( c < 1 )); then
    c=$(tput cols 2>/dev/null || echo "${COLUMNS:-50}")
  fi
  [[ "$c" =~ ^[0-9]+$ ]] || c=50
  (( c < 20 )) && c=20
  printf '%s' "$c"
}

cleanup() {
  trap - TERM INT EXIT
  printf '\r\033[2K\n\r\033[2K\033[1A\r\033[?7h\033[?25h'
  exit 0
}
trap cleanup TERM INT EXIT

# Disable auto-wrap + hide cursor so narrow Termux screens never wrap & repeat lines
printf '\033[?7l\033[?25l'

# Safety cap ~10s (180 frames * 0.06s)
steps=180
for (( i=0; i<steps; i++ )); do
  cols=$(get_cols)
  max_msg=$(( cols - 2 ))
  max_bar=$(( cols - 4 ))
  (( max_bar > 36 )) && max_bar=36
  (( max_bar < 8 )) && max_bar=8

  # Progress fill sweeps smoothly left -> right
  fill=$(( (i * 2) % (max_bar + 1) ))
  bar=""
  for (( b=0; b<max_bar; b++ )); do
    if (( b < fill )); then
      bar+="█"
    elif (( b == fill )); then
      bar+="▓"
    else
      bar+="░"
    fi
  done

  # Fit quote strictly within max_msg: marquee-scroll if narrower, bounce-pad if wider
  if (( msg_len > max_msg )); then
    pad=""
    scroll="${msg}   ${msg}"
    offset=$(( i % (msg_len + 3) ))
    shown="${scroll:offset:max_msg}"
  else
    shown="$msg"
    max_pad=$(( max_msg - msg_len ))
    if (( max_pad > 0 )); then
      pad_n=$(( i % (max_pad + 1) ))
      pad=$(printf '%*s' "$pad_n" '')
    else
      pad=""
    fi
  fi

  # Alternate vivid cyan/magenta/yellow accent on the bar
  c=$(( (i / 4) % 3 ))
  if (( c == 0 )); then
    col='\033[38;5;51m'
  elif (( c == 1 )); then
    col='\033[38;5;141m'
  else
    col='\033[38;5;213m'
  fi

  # Render on strictly 2 non-wrapping lines and return cursor to line 1
  printf '\r\033[2K%s\033[1;33m%s\033[0m\n\r\033[2K%b[%s]\033[0m\033[1A' "$pad" "$shown" "$col" "$bar"
  sleep 0.06
done
