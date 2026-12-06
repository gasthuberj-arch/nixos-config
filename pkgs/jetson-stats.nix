{
  lib,
  python3Packages,
  fetchurl,
}: let
  version = "7.3.0";
in
  python3Packages.buildPythonApplication {
    pname = "jetson-stats";
    inherit version;
    format = "wheel";

    src = fetchurl {
      url = "https://files.pythonhosted.org/packages/cf/fa/8d6f82f5df79478770586cf397937eca9900b190bde39a1e3e0df8ef6711/jetson_stats-${version}-py3-none-any.whl";
      hash = "sha256-497v9/ojMipdSX8GXh2gG7qM0cBhJgKgUCzvJU+sBPs=";
    };

    dependencies = with python3Packages; [
      smbus2
      distro
      nvidia-ml-py
    ];

    # Wheel has no test suite; verified live on Jetson hardware
    doCheck = false;

    postInstall = ''
      site="$out/${python3Packages.python.sitePackages}"
      "${python3Packages.python.pythonOnBuildForHost.interpreter}" - "$site" <<'PY'
      import pathlib, sys

      site = pathlib.Path(sys.argv[1])

      config_py = site / "jtop/core/config.py"
      old_config = (
          "def get_config_service(data_folder=JTOP_DATA_FOLDER):\n"
          "    path = sys.prefix\n"
          "    if hasattr(sys, 'real_prefix'):\n"
          "        path = sys.real_prefix\n"
          "    if hasattr(sys, 'base_prefix'):\n"
          "        path = sys.base_prefix\n"
          "    # Return directory folder\n"
          '    return "{path}/{data_folder}".format(path=path, data_folder=data_folder)'
      )
      new_config = (
          "def get_config_service(data_folder=JTOP_DATA_FOLDER):\n"
          '    return os.environ.get("JTOP_CONFIG_DIR", "/var/lib/jtop")'
      )
      text = config_py.read_text()
      assert old_config in text, "Expected get_config_service() body not found in jtop/core/config.py"
      config_py.write_text(text.replace(old_config, new_config, 1))

      jc_py = site / "jtop/core/jetson_clocks.py"
      old_jc = "PATH_JETSON_CLOCKS = ['/usr/bin/jetson_clocks', '/home/nvidia/jetson_clocks.sh']"
      new_jc = "PATH_JETSON_CLOCKS = ['/run/current-system/sw/bin/jetson_clocks', '/usr/bin/jetson_clocks', '/home/nvidia/jetson_clocks.sh']"
      text = jc_py.read_text()
      assert old_jc in text, "Expected PATH_JETSON_CLOCKS not found in jtop/core/jetson_clocks.py"
      jc_py.write_text(text.replace(old_jc, new_jc, 1))
      PY

      # Recompile bytecode after patching installed site-packages
      rm -rf "$site/jtop/core/__pycache__"
      "${python3Packages.python.pythonOnBuildForHost.interpreter}" -m compileall -q -f "$site/jtop/core"
      "${python3Packages.python.pythonOnBuildForHost.interpreter}" -O -m compileall -q -f "$site/jtop/core"
    '';

    meta = {
      description = "Simple package for monitoring and control of NVIDIA Jetson devices";
      homepage = "https://rnext.it/jetson_stats/";
      license = lib.licenses.mit;
      mainProgram = "jtop";
      platforms = lib.platforms.linux;
    };
  }
