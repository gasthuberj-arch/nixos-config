import Config

config :studio, StudioWeb.Endpoint,
  cache_static_manifest: "priv/static/cache_manifest.json",
  check_origin: [
    "https://*.spaces.homelab.lan",
    "//127.0.0.1",
    "//localhost"
  ]

config :logger, level: :info
