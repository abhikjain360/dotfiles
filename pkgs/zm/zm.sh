# Load untracked host aliases from ~/.config/dotfiles/local.env (ZM_HOSTS, ZM_WORK_HOST).
LOCAL_ENV="${XDG_CONFIG_HOME:-$HOME/.config}/dotfiles/local.env"
if [[ -r "$LOCAL_ENV" ]]; then
  # shellcheck disable=SC1090
  . "$LOCAL_ENV"
fi

KNOWN_HOSTS=()
if [[ -n "${ZM_HOSTS:-}" ]]; then
  read -r -a KNOWN_HOSTS <<<"$ZM_HOSTS"
fi
WORK_HOSTS=()
if [[ -n "${ZM_WORK_HOST:-}" ]]; then
  read -r -a WORK_HOSTS <<<"$ZM_WORK_HOST"
fi

usage() {
  cat <<'EOF'
Usage:
  zm [-a|--all | -w|--work]           Interactive picker (reads ZM_HOSTS / ZM_WORK_HOST from ~/.config/dotfiles/local.env)
  zm ls|list [-a|--all | -w|--work]   List sessions without fzf
  zm <name>                           Attach/create local zmx session (or <host>:main for hosts in ZM_HOSTS)
  zm <host>:<name>                    Attach/create remote zmx session with auto-reconnect
  zm local:<name>                     Force local zmx session
  zm kill|k <target>                  Kill local or <host>:<name> session
  zm -h|--help                        Show this help
EOF
}

validate_name() {
  local label="$1" value="$2"
  if [[ ! "$value" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    printf 'zm: invalid %s %q (allowed: [A-Za-z0-9][A-Za-z0-9._-]*)\n' "$label" "$value" >&2
    return 1
  fi
}

is_known_host() {
  local needle="$1" h
  for h in "${KNOWN_HOSTS[@]}"; do
    [[ "$h" == "$needle" ]] && return 0
  done
  return 1
}

own_zellij_tab_id() {
  if [[ -n "${ZELLIJ:-}" && -n "${ZELLIJ_PANE_ID:-}" && "${ZELLIJ_PANE_ID}" =~ ^[0-9]+$ ]] \
    && command -v zellij >/dev/null 2>&1; then
    zellij action list-panes --tab --json 2>/dev/null \
      | jq -r --argjson pid "$ZELLIJ_PANE_ID" '.[] | select(.is_plugin == false and .id == $pid) | .tab_id' \
      | head -n 1
  fi
}

set_title() {
  local tab_id=""
  tab_id=$(own_zellij_tab_id) || tab_id=""
  if [[ -n "$tab_id" ]]; then
    zellij action rename-tab-by-id "$tab_id" "$1" >/dev/null 2>&1 || true
  fi
  [[ -t 1 ]] && printf '\033]0;%s\007' "$1" || true
}

set_resurrect_cmd() {
  if [[ -n "${ZELLIJ:-}" ]] && command -v zellij >/dev/null 2>&1; then
    zellij action set-resurrect-command -- "$@" >/dev/null 2>&1 || true
  fi
}

clear_resurrect_cmd() {
  if [[ -n "${ZELLIJ:-}" ]] && command -v zellij >/dev/null 2>&1; then
    zellij action set-resurrect-command --clear >/dev/null 2>&1 || true
  fi
}

reset_title() {
  local tab_id=""
  tab_id=$(own_zellij_tab_id) || tab_id=""
  if [[ -n "$tab_id" ]]; then
    zellij action undo-rename-tab --tab-id "$tab_id" >/dev/null 2>&1 || true
  fi
  clear_resurrect_cmd
  [[ -t 1 ]] && printf '\033]0;\007' || true
}

default_remote_hosts() {
  local scope="$1"
  case "$scope" in
    all)
      (( ${#KNOWN_HOSTS[@]} )) && printf '%s\n' "${KNOWN_HOSTS[@]}"
      ;;
    work)
      (( ${#WORK_HOSTS[@]} )) && printf '%s\n' "${WORK_HOSTS[@]}"
      ;;
    default)
      if [[ "$(uname -s)" == "Darwin" ]] && (( ${#KNOWN_HOSTS[@]} )); then
        printf '%s\n' "${KNOWN_HOSTS[@]}"
      fi
      ;;
  esac
}

collect_sessions() {
  local scope="$1"
  local tmpdir
  tmpdir=$(mktemp -d)

  (
    zmx list --short 2>/dev/null | sed 's/^/local:/' >"$tmpdir/00_local" || true
  ) &

  local -a hosts=()
  local h idx=1
  while IFS= read -r h; do
    [[ -n "$h" ]] && hosts+=("$h")
  done < <(default_remote_hosts "$scope")

  for h in "${hosts[@]}"; do
    local out
    out=$(printf '%s/%02d_%s' "$tmpdir" "$idx" "$h")
    idx=$((idx + 1))
    (
      # ControlMaster=no: reuse an existing ControlMaster if present, but NEVER
      # create a persistent master with ForwardAgent=no / ClearAllForwardings=yes
      # (otherwise later interactive tabs lose SSH agent forwarding until reboot).
      ssh -o BatchMode=yes \
          -o ConnectTimeout=2 \
          -o ControlMaster=no \
          -o ClearAllForwardings=yes \
          -o ForwardAgent=no \
          -- "$h" \
          'PATH="$HOME/.nix-profile/bin:/etc/profiles/per-user/$USER/bin:$PATH" ZMX_DIR_MODE=0700 ZMX_LOG_MODE=0600 zmx list --short 2>/dev/null || true' \
          2>/dev/null | sed "s/^/${h}:/" >"$out" || true
    ) &
  done

  wait

  local f
  for f in "$tmpdir"/*; do
    [[ -s "$f" ]] && cat "$f"
  done
  rm -rf "$tmpdir"
}

attach_local() {
  local session="$1"
  validate_name "session" "$session"
  trap reset_title EXIT
  set_title "$session"
  set_resurrect_cmd zm "local:${session}"
  ZMX_NO_DETACH_KEY=1 zmx attach "$session"
}

attach_remote() {
  local host="$1" session="$2"
  validate_name "host" "$host"
  validate_name "session" "$session"

  if [[ -n "${ZMX_SESSION:-}" ]]; then
    printf 'zm: note: already inside local zmx session %q (open a new Zellij tab to avoid nesting)\n' "$ZMX_SESSION" >&2
  fi

  local remote_cmd
  # Remote PATH is single-quoted so $HOME/$USER/$PATH expand on the remote host.
  # $session is strictly validated above against ^[A-Za-z0-9][A-Za-z0-9._-]*$.
  # ZMX_NO_DETACH_KEY=1 frees Ctrl+\ for Neovim terminal mode (<C-\> -> <C-\><C-n>).
  # shellcheck disable=SC2016
  remote_cmd='PATH="$HOME/.nix-profile/bin:/etc/profiles/per-user/$USER/bin:$PATH" ZMX_DIR_MODE=0700 ZMX_LOG_MODE=0600 ZMX_NO_DETACH_KEY=1 exec zmx attach '"$session"

  local stop=0
  trap 'stop=1' INT
  trap reset_title EXIT
  set_resurrect_cmd zm "${host}:${session}"

  while (( ! stop )); do
    set_title "${host}:${session}"
    local rc=0
    ssh -t \
        -o ServerAliveInterval=15 \
        -o ServerAliveCountMax=3 \
        -- "$host" "$remote_cmd" || rc=$?

    if (( rc == 0 )); then
      return 0
    elif (( rc == 255 )); then
      (( stop )) && return 130
      printf '\033[2m[zm] connection to %s:%s dropped — reconnecting in 2s (Ctrl+C to stop)...\033[0m\n' "$host" "$session" >&2
      sleep 2 || return 130
    else
      if (( rc == 127 )); then
        printf 'zm: zmx not found on %s (deploy dotfiles there first)\n' "$host" >&2
      fi
      return "$rc"
    fi
  done
}

dispatch_target() {
  local target="$1"
  if [[ "$target" == *:* ]]; then
    local host="${target%%:*}"
    local session="${target#*:}"
    [[ -z "$session" ]] && session="main"
    if [[ -z "$host" || "$host" == "local" ]]; then
      attach_local "$session"
    else
      attach_remote "$host" "$session"
    fi
  elif is_known_host "$target"; then
    attach_remote "$target" "main"
  else
    attach_local "$target"
  fi
}

kill_target() {
  local target="$1"
  if [[ "$target" == *:* ]]; then
    local host="${target%%:*}"
    local session="${target#*:}"
    if [[ -z "$host" || "$host" == "local" ]]; then
      validate_name "session" "$session"
      zmx kill "$session"
    else
      validate_name "host" "$host"
      validate_name "session" "$session"
      local remote_cmd
      # shellcheck disable=SC2016
      remote_cmd='PATH="$HOME/.nix-profile/bin:/etc/profiles/per-user/$USER/bin:$PATH" ZMX_DIR_MODE=0700 ZMX_LOG_MODE=0600 zmx kill '"$session"
      ssh -o BatchMode=yes -o ConnectTimeout=5 -o ControlMaster=no -o ClearAllForwardings=yes -o ForwardAgent=no -- "$host" "$remote_cmd"
    fi
  else
    validate_name "session" "$target"
    zmx kill "$target"
  fi
}

pick_session() {
  local scope="$1"
  local sessions
  sessions=$(collect_sessions "$scope")

  local header="Enter: attach or create (e.g. main, host:dev)"

  local out rc=0
  out=$(printf '%s\n' "$sessions" | sed '/^$/d' | fzf \
    --prompt="zm> " \
    --height=40% \
    --reverse \
    --print-query \
    --header="$header") || rc=$?

  # fzf returns 0 on match, 1 on no match (user typed a new session), 130 on Esc/Ctrl-C
  if (( rc != 0 && rc != 1 )); then
    return 0
  fi

  local query selection choice
  query=$(printf '%s\n' "$out" | sed -n '1p')
  selection=$(printf '%s\n' "$out" | sed -n '2p')
  choice="${selection:-$query}"
  [[ -z "$choice" ]] && return 0

  dispatch_target "$choice"
}

main() {
  local scope="default"
  local mode="pick"
  local arg=""

  while (( $# > 0 )); do
    case "$1" in
      -h|--help|help)
        usage
        return 0
        ;;
      -a|--all)
        scope="all"
        shift
        ;;
      -w|--work)
        scope="work"
        shift
        ;;
      -l|--list|ls|list)
        mode="list"
        shift
        ;;
      -k|--kill|kill|k)
        mode="kill"
        shift
        if (( $# == 0 )); then
          printf 'zm: kill requires a target (<name> or <host>:<name>)\n' >&2
          return 2
        fi
        arg="$1"
        shift
        ;;
      --)
        shift
        if (( $# > 0 )); then
          mode="attach"
          arg="$1"
          shift
        fi
        break
        ;;
      -*)
        printf 'zm: unknown option %q\n' "$1" >&2
        usage >&2
        return 2
        ;;
      *)
        mode="attach"
        arg="$1"
        shift
        break
        ;;
    esac
  done

  case "$mode" in
    list)
      collect_sessions "$scope"
      ;;
    kill)
      kill_target "$arg"
      ;;
    attach)
      dispatch_target "$arg"
      ;;
    pick)
      pick_session "$scope"
      ;;
  esac
}

main "$@"
