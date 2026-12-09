# A read-only /sbin/ldconfig so Python's ctypes.util.find_library sees the nix-ld libraries
# (pyseccomp needs it for libseccomp). find_library runs the hardcoded /sbin/ldconfig -p before
# falling back to gcc/ld with LIBRARY_PATH/LD_LIBRARY_PATH; sandboxes that exec children with a
# scrubbed env (qualitatio's compile host) drop those vars, so only the fixed path survives.
# dlopen itself already works there: nix-ld falls back to its default lib dir without the env.
# The shim never touches /etc/ld.so.cache, so no loader's search order changes.
#
# Dropping this module does not remove /sbin/ldconfig (tmpfiles never deletes L entries); the
# link dangles after GC, which find_library tolerates, but `sudo rm -r /sbin` cleans it up.
{
  config,
  lib,
  pkgs,
  ...
}: let
  glibcLdconfig = "${pkgs.glibc.bin}/bin/ldconfig";
  # -X skips symlink updates; -f /dev/null ignores /etc/ld.so.conf. glibc still adds its own
  # trusted lib dir, so libc and friends are listed too (harmless: callers get only sonames).
  cache = pkgs.runCommand "nix-ld-ld.so.cache" {} ''
    ${glibcLdconfig} -X -f /dev/null -C $out \
      ${lib.concatMapStringsSep " " (p: "${lib.getLib p}/lib") config.programs.nix-ld.libraries}
  '';
  ldconfig = pkgs.writeShellScript "ldconfig" ''
    # Nix owns the library set, so anything but a cache query is a no-op.
    for arg in "$@"; do
      case "$arg" in
        -p | --print-cache) exec ${glibcLdconfig} -p -C ${cache} ;;
      esac
    done
  '';
in {
  config = lib.mkIf config.programs.nix-ld.enable {
    systemd.tmpfiles.rules = [
      "d /sbin 0755 root root -"
      "L+ /sbin/ldconfig - - - - ${ldconfig}"
    ];
  };
}
