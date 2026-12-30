{
  lib,
  writers,
  profiles ? [
    "personal"
    "work"
  ],
}:

let
  profileSetExpr =
    "frozenset({" + lib.concatMapStringsSep ", " (p: ''"${p}"'') profiles + "})";
  src = builtins.replaceStrings
    [ ''ALLOWED_PROFILES = frozenset({"personal", "work"})'' ]
    [ "ALLOWED_PROFILES = ${profileSetExpr}" ]
    (builtins.readFile ./helium-bridge.py);
in
writers.writePython3Bin "helium-bridge" {
  flakeIgnore = [
    "E501"
    "E203"
    "E265"
    "W503"
  ];
} src
