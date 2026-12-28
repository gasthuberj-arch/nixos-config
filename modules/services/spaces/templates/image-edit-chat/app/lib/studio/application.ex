defmodule Studio.Application do
  @moduledoc false

  use Application

  @impl true
  def start(_type, _args) do
    base_children = [
      {Phoenix.PubSub, name: Studio.PubSub}
    ]

    backend_children =
      if Application.get_env(:studio, :start_children, true) do
        [
          Studio.ThreadStore,
          Studio.SdServer,
          Studio.Downloader,
          Studio.JobRunner
        ]
      else
        []
      end

    children = base_children ++ backend_children ++ [StudioWeb.Endpoint]
    opts = [strategy: :one_for_one, name: Studio.Supervisor]
    Supervisor.start_link(children, opts)
  end

  @impl true
  def config_change(changed, _new, removed) do
    StudioWeb.Endpoint.config_change(changed, removed)
    :ok
  end
end
