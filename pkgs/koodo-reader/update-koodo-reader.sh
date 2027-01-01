set -euo pipefail

out="$(dirname "$0")/koodo-reader.json"

curl -fsSL https://api.github.com/repos/koodo-reader/koodo-reader/releases/latest |
  jq -e '
    {
      version: (.tag_name | ltrimstr("v")),
      sha256: (
        [
          .assets[]
          | (.name | capture("-(?<arch>arm64|x64)\\.dmg$")) as $m
          | { key: $m.arch, value: (.digest | ltrimstr("sha256:")) }
        ]
        | from_entries
      )
    }
    | select((.sha256 | keys) == ["arm64", "x64"])
  ' >"$out.new"

mv "$out.new" "$out"
jq -r '"koodo-reader \(.version)"' "$out"
