{
  writeShellApplication,
  fzf,
  jq,
  openssh,
  zmx,
}:

writeShellApplication {
  name = "zm";
  runtimeInputs = [
    fzf
    jq
    openssh
    zmx
  ];
  text = builtins.readFile ./zm.sh;
}
