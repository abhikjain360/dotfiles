{ writeShellApplication, uv }:

writeShellApplication {
  name = "claude-swap";
  runtimeInputs = [ uv ];
  text = builtins.readFile ./claude-swap.sh;
}
