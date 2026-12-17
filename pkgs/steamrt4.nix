{
  lib,
  stdenvNoCC,
  fetchurl,
}: let
  version = "4.0.20261209.273066";
in
  stdenvNoCC.mkDerivation {
    pname = "steamrt4";
    inherit version;

    src = fetchurl {
      url = "https://repo.steampowered.com/steamrt4/images/${version}/SteamLinuxRuntime_4.tar.xz";
      sha256 = "137c4bbb3527de425518e404b9b188c88f07886fecc29504134f29e7f28ee0ef";
    };

    dontConfigure = true;
    dontBuild = true;
    dontFixup = true;

    installPhase = ''
      runHook preInstall
      mkdir -p "$out"
      cp -a . "$out/"
      ln -s _v2-entry-point "$out/umu"
      printf 'ok\n' > "$out/.installed.ok"
      runHook postInstall
    '';

    meta = {
      description = "Steam Linux Runtime 4 (steamrt4) for umu-launcher / Proton 11+";
      homepage = "https://repo.steampowered.com/steamrt4/";
      license = lib.licenses.unfree;
      platforms = ["x86_64-linux"];
    };
  }
