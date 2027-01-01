{
  lib,
  stdenvNoCC,
  fetchurl,
  undmg,
}:

let
  release = lib.importJSON ./koodo-reader.json;

  arch =
    {
      aarch64-darwin = "arm64";
      x86_64-darwin = "x64";
    }
    .${stdenvNoCC.hostPlatform.system}
      or (throw "koodo-reader: unsupported system ${stdenvNoCC.hostPlatform.system}");
in
stdenvNoCC.mkDerivation {
  pname = "koodo-reader";
  inherit (release) version;

  src = fetchurl {
    url = "https://github.com/koodo-reader/koodo-reader/releases/download/v${release.version}/Koodo-Reader-${release.version}-${arch}.dmg";
    sha256 = release.sha256.${arch};
  };

  sourceRoot = ".";
  dontFixup = true;
  nativeBuildInputs = [ undmg ];

  installPhase = ''
    runHook preInstall
    mkdir -p $out/Applications
    cp -R "Koodo Reader.app" $out/Applications/
    runHook postInstall
  '';

  meta = {
    description = "Cross-platform ebook reader";
    homepage = "https://github.com/koodo-reader/koodo-reader";
    license = lib.licenses.agpl3Only;
    sourceProvenance = with lib.sourceTypes; [ binaryNativeCode ];
    platforms = lib.platforms.darwin;
  };
}
