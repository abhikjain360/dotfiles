{
  writers,
}:

writers.writePython3Bin "helium-bridge" {
  flakeIgnore = [
    "E501"
    "E203"
    "E265"
    "W503"
  ];
} (builtins.readFile ./helium-bridge.py)
