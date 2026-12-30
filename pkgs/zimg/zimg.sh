# Load untracked host aliases from ~/.config/dotfiles/local.env (ZM_HOSTS).
LOCAL_ENV="${XDG_CONFIG_HOME:-$HOME/.config}/dotfiles/local.env"
if [[ -r "$LOCAL_ENV" ]]; then
  # shellcheck disable=SC1090
  . "$LOCAL_ENV"
fi

KNOWN_HOSTS=()
if [[ -n "${ZM_HOSTS:-}" ]]; then
  read -r -a KNOWN_HOSTS <<<"$ZM_HOSTS"
fi
TMP_PNG=""

cleanup() {
  [[ -n "${TMP_PNG:-}" ]] && rm -f "$TMP_PNG"
}
trap cleanup EXIT

usage() {
  cat <<'EOF'
Usage:
  zimg [host|local]   Save macOS clipboard image to the active Zellij pane's host
                      (auto-detected from the focused tab/pane) and paste its path.
EOF
}

is_known_host() {
  local needle="$1" h
  for h in "${KNOWN_HOSTS[@]}"; do
    [[ "$h" == "$needle" ]] && return 0
  done
  return 1
}

validate_name() {
  local label="$1" value="$2"
  if [[ ! "$value" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    printf 'zimg: invalid %s %q\n' "$label" "$value" >&2
    return 1
  fi
}

# Export macOS pasteboard image (PNG/TIFF/JPEG or copied image file) as PNG to $1.
extract_clipboard_png() {
  local out_path="$1"
  /usr/bin/osascript -l JavaScript - "$out_path" <<'JXA'
ObjC.import("AppKit");
ObjC.import("Foundation");

function run(argv) {
  var outPath = argv[0];
  var pb = $.NSPasteboard.generalPasteboard;

  // 1. Direct PNG data
  var png = pb.dataForType($("public.png"));
  if (png && !png.isNil() && png.length > 0) {
    if (png.writeToFileAtomically($(outPath), true)) return "ok";
  }

  // 2. Direct TIFF or JPEG data -> convert to PNG
  var types = ["public.tiff", "public.jpeg"];
  for (var i = 0; i < types.length; i++) {
    var data = pb.dataForType($(types[i]));
    if (data && !data.isNil() && data.length > 0) {
      var rep = $.NSBitmapImageRep.imageRepWithData(data);
      if (rep && !rep.isNil()) {
        var encoded = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
        if (encoded && !encoded.isNil() && encoded.writeToFileAtomically($(outPath), true)) {
          return "ok";
        }
      }
    }
  }

  // 3. Copied image file URL in Finder
  var urlStr = pb.stringForType($("public.file-url"));
  if (urlStr && !urlStr.isNil()) {
    var url = $.NSURL.URLWithString(urlStr);
    if (url && !url.isNil()) {
      var filePath = ObjC.unwrap(url.path);
      if (/\.(png|jpe?g|webp|gif|tiff?)$/i.test(filePath)) {
        var img = $.NSImage.alloc.initWithContentsOfFile($(filePath));
        if (img && !img.isNil()) {
          var tiff = img.TIFFRepresentation;
          if (tiff && !tiff.isNil()) {
            var imgRep = $.NSBitmapImageRep.imageRepWithData(tiff);
            if (imgRep && !imgRep.isNil()) {
              var out = imgRep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
              if (out && !out.isNil() && out.writeToFileAtomically($(outPath), true)) {
                return "ok";
              }
            }
          }
        }
      }
    }
  }

  return "none";
}
JXA
}

# Resolve active Zellij session name from env, frontmost Zellij GUI window, or active sessions.
detect_session() {
  if [[ -n "${ZELLIJ_SESSION_NAME:-}" ]]; then
    printf '%s\n' "$ZELLIJ_SESSION_NAME"
    return 0
  fi

  local sessions
  sessions=$(zellij list-sessions --no-formatting 2>/dev/null | awk '!/\(EXITED/ {print $1}') || sessions=""
  [[ -z "$sessions" ]] && return 1

  # Ask macOS for the frontmost zellij terminal window title.
  local win_title=""
  win_title=$(/usr/bin/osascript -e '
    tell application "System Events"
      repeat with p in (every process whose name is "zellij")
        try
          return name of window 1 of p
        end try
      end repeat
    end tell
  ' 2>/dev/null) || win_title=""

  if [[ -n "$win_title" ]]; then
    local candidate="$win_title"
    candidate="${candidate#zellij: }"
    candidate="${candidate%% | *}"
    if printf '%s\n' "$sessions" | grep -Fxq "$candidate"; then
      printf '%s\n' "$candidate"
      return 0
    fi
  fi

  # Fallback: if there is a single active session (or a single session with clients), use it.
  local count
  count=$(printf '%s\n' "$sessions" | sed '/^$/d' | wc -l | tr -d ' ')
  if [[ "$count" == "1" ]]; then
    printf '%s\n' "$sessions"
    return 0
  fi

  local s matched="" matched_count=0
  while IFS= read -r s; do
    [[ -n "$s" ]] || continue
    if zellij -s "$s" action list-clients 2>/dev/null | awk 'NR>1 {found=1} END{exit !found}'; then
      matched="$s"
      matched_count=$((matched_count + 1))
    fi
  done <<< "$sessions"
  if [[ "$matched_count" == "1" ]]; then
    printf '%s\n' "$matched"
    return 0
  fi

  # Last resort: first listed live session.
  printf '%s\n' "$sessions" | head -n 1
}

# Detect remote host from the session's active tab name (set by `zm` as `<host>:<session>`)
# or from the focused pane's running command.
detect_host() {
  local session="$1"
  local tab_name=""
  tab_name=$(zellij -s "$session" action current-tab-info 2>/dev/null | awk -F': ' '/^name:/ {print $2; exit}') || tab_name=""

  if [[ "$tab_name" == *:* ]]; then
    local prefix="${tab_name%%:*}"
    if is_known_host "$prefix"; then
      printf '%s\n' "$prefix"
      return 0
    fi
  fi

  # Fallback: inspect running command in the focused client pane.
  local cmd=""
  cmd=$(zellij -s "$session" action list-clients 2>/dev/null | awk 'NR==2 {for (i=3; i<=NF; i++) printf "%s ", $i}') || cmd=""
  local h
  for h in "${KNOWN_HOSTS[@]}"; do
    case " $cmd " in
      *" zm $h "*|*" zm ${h}:"*|*" ssh "*" $h "*|*" ssh "*" $h:"*)
        printf '%s\n' "$h"
        return 0
        ;;
    esac
  done

  printf 'local\n'
}

main() {
  local explicit_host=""
  case "${1:-}" in
    -h|--help)
      usage
      return 0
      ;;
    "")
      ;;
    *)
      explicit_host="$1"
      validate_name "host" "$explicit_host"
      ;;
  esac

  umask 077
  TMP_PNG=$(mktemp /tmp/zimg-XXXXXX)

  local status
  status=$(extract_clipboard_png "$TMP_PNG") || status="none"
  if [[ "$status" != "ok" || ! -s "$TMP_PNG" ]]; then
    printf 'No image in clipboard\n' >&2
    return 1
  fi

  local size_bytes size_kb
  size_bytes=$(wc -c < "$TMP_PNG" | tr -d ' ')
  size_kb=$(( (size_bytes + 1023) / 1024 ))

  local session=""
  session=$(detect_session) || session=""

  local host="$explicit_host"
  if [[ -z "$host" ]]; then
    if [[ -n "$session" ]]; then
      host=$(detect_host "$session")
    else
      host="local"
    fi
  fi

  local fname dest_path
  fname="img-$(date +%Y%m%d-%H%M%S)-$$.png"

  if [[ "$host" == "local" ]]; then
    local local_dir="/tmp/clip-${USER}"
    mkdir -p "$local_dir"
    chmod 700 "$local_dir"
    find "$local_dir" -maxdepth 1 -name 'img-*.png' -mmin +1440 -delete 2>/dev/null || true
    dest_path="${local_dir}/${fname}"
    cp "$TMP_PNG" "$dest_path"
    chmod 600 "$dest_path"
  else
    local remote_cmd
    # Remote $USER/$d/$f expand on the target host; $fname is generated safely above.
    # ControlMaster=no reuses an existing ControlMaster without ever creating a poisoned one.
    # shellcheck disable=SC2016
    remote_cmd='umask 077 && d="/tmp/clip-$USER" && mkdir -p "$d" && chmod 700 "$d" && { find "$d" -maxdepth 1 -name "img-*.png" -mmin +1440 -delete 2>/dev/null || true; } && f="$d/'"$fname"'" && cat > "$f" && printf "%s\n" "$f"'
    dest_path=$(ssh -o BatchMode=yes \
        -o ConnectTimeout=5 \
        -o ControlMaster=no \
        -o ClearAllForwardings=yes \
        -o ForwardAgent=no \
        -- "$host" "$remote_cmd" < "$TMP_PNG")
    if [[ -z "$dest_path" ]]; then
      printf 'Failed to upload image to %s\n' "$host" >&2
      return 1
    fi
  fi

  if [[ -n "$session" ]]; then
    zellij -s "$session" action paste "${dest_path} " >/dev/null
  else
    printf '%s\n' "$dest_path"
  fi

  if [[ "$host" == "local" ]]; then
    printf 'Pasted %s (%s KB)\n' "$dest_path" "$size_kb"
  else
    printf 'Pasted %s:%s (%s KB)\n' "$host" "$dest_path" "$size_kb"
  fi
}

main "$@"
