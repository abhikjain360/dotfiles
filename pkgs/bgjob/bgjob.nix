{ lib, writers }:

writers.writePython3Bin "bgjob" {
  flakeIgnore = [
    "E501"
    "W503"
  ];
} (lib.removePrefix "#!/usr/bin/env python3\n" (builtins.readFile ./bgjob.py))
