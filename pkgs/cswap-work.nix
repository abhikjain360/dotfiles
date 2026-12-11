{ writeShellApplication, callPackage }:

let
  claudeSwap = callPackage ./claude-swap.nix { };
in
writeShellApplication {
  name = "cswap-work";
  runtimeInputs = [ claudeSwap ];
  text = builtins.readFile ./cswap-work.sh;
}
