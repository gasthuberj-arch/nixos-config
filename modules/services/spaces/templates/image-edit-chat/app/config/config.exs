import Config

config :studio,
  data_dir: "/data",
  hf_home: "/cache/huggingface",
  sd_server_url: "http://127.0.0.1:8368",
  sd_server_bin: "/usr/local/bin/sd-server",
  sd_model_dir: "/data/sd-models",
  sd_server_port: 8368,
  sd_server_autostart: true,
  sync_recipes_on_boot: true,
  hf_bridge: Studio.HfBridge.Python,
  scripts_dir: Path.expand("../../scripts", __DIR__)

config :studio, StudioWeb.Endpoint,
  url: [host: "localhost"],
  adapter: Bandit.PhoenixAdapter,
  render_errors: [
    formats: [html: StudioWeb.ErrorHTML, json: StudioWeb.ErrorJSON],
    layout: false
  ],
  pubsub_server: Studio.PubSub,
  live_view: [signing_salt: "studio_lv_salt"]

config :esbuild,
  version: "0.24.2",
  studio: [
    args:
      ~w(js/app.js --bundle --target=es2017 --outdir=../priv/static/assets --external:/fonts/* --external:/images/*),
    cd: Path.expand("../assets", __DIR__),
    env: %{"NODE_PATH" => Path.expand("../deps", __DIR__)}
  ]

config :tailwind,
  version: "3.4.17",
  studio: [
    args: ~w(
      --config=tailwind.config.js
      --input=css/app.css
      --output=../priv/static/assets/app.css
    ),
    cd: Path.expand("../assets", __DIR__)
  ]

config :logger, :console,
  format: "$time $metadata[$level] $message\n",
  metadata: [:request_id]

config :phoenix, :json_library, Jason

import_config "#{config_env()}.exs"
