{
  writeShellApplication,
  callPackage,
  stdenv,
}:

let
  claudeSwap = callPackage ./claude-swap.nix { };
in
writeShellApplication {
  name = "cswap-work";
  runtimeInputs = [ claudeSwap ];
  text = builtins.readFile (
    if stdenv.hostPlatform.isDarwin then ./cswap-work.sh else ./cswap-work-linux.sh
  );
}
