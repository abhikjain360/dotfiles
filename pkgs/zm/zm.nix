{
  writeShellApplication,
  fzf,
  openssh,
  zmx,
}:

writeShellApplication {
  name = "zm";
  runtimeInputs = [
    fzf
    openssh
    zmx
  ];
  text = builtins.readFile ./zm.sh;
}
