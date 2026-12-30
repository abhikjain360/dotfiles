{ lib, writers }:

writers.writePython3Bin "cl" {
  flakeIgnore = [
    "E501"
    "W503"
  ];
} (lib.removePrefix "#!/usr/bin/env python3\n" (builtins.readFile ./cl.py))
