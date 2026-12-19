{
  writers,
}:

writers.writePython3Bin "browserpass-host" {
  flakeIgnore = [
    "E501"
    "E265"
  ];
} (builtins.readFile ./browserpass-host.py)
