import Config

if System.get_env("PHX_SERVER") do
  config :studio, StudioWeb.Endpoint, server: true
end

data_dir = System.get_env("DATA_DIR") || Application.get_env(:studio, :data_dir, "/data")
sd_server_port = String.to_integer(System.get_env("SD_SERVER_PORT") || "8368")
sd_server_url = System.get_env("SD_SERVER_URL") || "http://127.0.0.1:#{sd_server_port}"
sd_server_bin = System.get_env("SD_SERVER_BIN") || "/usr/local/bin/sd-server"
sd_model_dir = System.get_env("SD_MODEL_DIR") || Path.join(data_dir, "sd-models")
hf_home = System.get_env("HF_HOME") || "/cache/huggingface"
scripts_dir = System.get_env("SCRIPTS_DIR") || Application.get_env(:studio, :scripts_dir)

parse_bool = fn
  nil, default -> default
  val, _default -> String.downcase(String.trim(val)) in ["1", "true", "yes", "on"]
end

default_autostart = config_env() == :prod
sd_server_autostart = parse_bool.(System.get_env("SD_SERVER_AUTOSTART"), default_autostart)

if config_env() != :test do
  config :studio,
    data_dir: data_dir,
    hf_home: hf_home,
    scripts_dir: scripts_dir,
    sd_server_url: sd_server_url,
    sd_server_port: sd_server_port,
    sd_server_bin: sd_server_bin,
    sd_model_dir: sd_model_dir,
    sd_server_autostart: sd_server_autostart
end

if config_env() == :prod do
  secret_key_base =
    System.get_env("SECRET_KEY_BASE") ||
      raise """
      environment variable SECRET_KEY_BASE is missing.
      Generate one with: python3 -c 'import secrets; print(secrets.token_hex(64), end="")'
      """

  port = String.to_integer(System.get_env("PORT") || "4000")

  config :studio, StudioWeb.Endpoint,
    http: [ip: {0, 0, 0, 0}, port: port],
    secret_key_base: secret_key_base,
    check_origin: [
      "https://*.spaces.homelab.lan",
      "//127.0.0.1",
      "//localhost"
    ]
end
