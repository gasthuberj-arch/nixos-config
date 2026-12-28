defmodule StudioWeb.HealthController do
  use StudioWeb, :controller

  alias Studio.{Downloader, JobRunner, SdServer}

  def index(conn, _params) do
    sd_ready = safe_call(fn -> SdServer.ready?() end, false)
    busy = safe_call(fn -> JobRunner.busy?() or Downloader.busy?() end, false)

    json(conn, %{
      status: "ok",
      sd_server_ready: sd_ready,
      busy: busy
    })
  end

  defp safe_call(fun, default) do
    fun.()
  catch
    :exit, _ -> default
  end
end
