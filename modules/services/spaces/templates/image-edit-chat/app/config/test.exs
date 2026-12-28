import Config

config :studio, StudioWeb.Endpoint,
  http: [ip: {127, 0, 0, 1}, port: 4002],
  check_origin: [
    "https://*.spaces.homelab.lan",
    "//127.0.0.1",
    "//localhost"
  ],
  secret_key_base:
    System.get_env("SECRET_KEY_BASE") || String.duplicate("test-secret-key-base-", 4),
  server: false

config :studio,
  sd_server_autostart: false,
  sync_recipes_on_boot: false,
  data_dir: Path.join(System.tmp_dir!(), "studio_test_data"),
  hf_home: Path.join(System.tmp_dir!(), "studio_test_hf_cache")

config :logger, level: :warning
config :phoenix, :plug_init_mode, :runtime
config :phoenix_live_view, enable_expensive_runtime_checks: true
