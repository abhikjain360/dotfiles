{
  lib,
  buildGoModule,
  fetchFromGitHub,
}:

let
  version = "2.5.2";
in
buildGoModule {
  pname = "koodo-sync";
  inherit version;

  src = fetchFromGitHub {
    owner = "koodo-reader";
    repo = "koodo-reader";
    tag = "v${version}";
    hash = "sha256-mGpIlwe+ryhgWNXsjYBm+R57LR/07MqjvoIXaZZnGS8=";
  };

  modRoot = "httpserver";
  vendorHash = "sha256-P7Viwr2hrzrVCac04v9NNePGgLsXQfiEoMe3nIVjkio=";

  postInstall = ''
    mv $out/bin/httpserver $out/bin/koodo-sync
  '';

  meta = {
    description = "Self-hosted sync server for Koodo Reader";
    homepage = "https://github.com/koodo-reader/koodo-reader";
    license = lib.licenses.agpl3Only;
    mainProgram = "koodo-sync";
  };
}
