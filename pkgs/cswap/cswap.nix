{
  writeShellApplication,
  uv,
}:

writeShellApplication {
  name = "cswap";
  runtimeInputs = [ uv ];
  text = builtins.readFile ./cswap.sh;
}
