defmodule StudioWeb.Endpoint do
  use Phoenix.Endpoint, otp_app: :studio

  @session_options [
    store: :cookie,
    key: "_studio_key",
    signing_salt: "studio_session_salt",
    same_site: "Lax"
  ]

  socket "/live", Phoenix.LiveView.Socket,
    websocket: [connect_info: [session: @session_options]],
    longpoll: [connect_info: [session: @session_options]]

  plug Plug.RewriteOn, [:x_forwarded_proto, :x_forwarded_host]

  plug Plug.Static,
    at: "/",
    from: :studio,
    gzip: false,
    only: StudioWeb.static_paths()

  if code_reloading? do
    plug Phoenix.CodeReloader
  end

  plug Plug.RequestId
  plug Plug.Telemetry, event_prefix: [:phoenix, :endpoint]

  plug Plug.Parsers,
    parsers: [:urlencoded, :multipart, :json],
    pass: ["*/*"],
    json_decoder: Phoenix.json_library()

  plug Plug.MethodOverride
  plug Plug.Head
  plug Plug.Session, @session_options
  plug StudioWeb.Router
end
