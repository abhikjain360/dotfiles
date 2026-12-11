{
  writeShellApplication,
  uv,
  stdenv,
}:

writeShellApplication {
  name = "claude-swap";
  runtimeInputs = [ uv ];
  text = builtins.readFile (
    if stdenv.hostPlatform.isDarwin then ./claude-swap.sh else ./claude-swap-linux.sh
  );
}
