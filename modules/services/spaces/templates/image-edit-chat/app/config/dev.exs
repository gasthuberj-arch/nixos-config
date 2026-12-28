import Config

config :studio, StudioWeb.Endpoint,
  http: [ip: {127, 0, 0, 1}, port: String.to_integer(System.get_env("PORT") || "4000")],
  check_origin: [
    "https://*.spaces.homelab.lan",
    "//127.0.0.1",
    "//localhost"
  ],
  code_reloader: true,
  debug_errors: true,
  secret_key_base:
    System.get_env("SECRET_KEY_BASE") || String.duplicate("dev-secret-key-base-0", 4),
  watchers: []

config :studio,
  sd_server_autostart: false,
  data_dir: Path.expand("../tmp/dev-data", __DIR__),
  sd_model_dir: Path.expand("../tmp/dev-data/sd-models", __DIR__)

config :logger, :console, format: "[$level] $message\n"
config :phoenix, :stacktrace_depth, 20
config :phoenix, :plug_init_mode, :runtime
