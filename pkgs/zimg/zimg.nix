{
  writeShellApplication,
  openssh,
  zellij,
}:

writeShellApplication {
  name = "zimg";
  runtimeInputs = [
    openssh
    zellij
  ];
  text = builtins.readFile ./zimg.sh;
}
