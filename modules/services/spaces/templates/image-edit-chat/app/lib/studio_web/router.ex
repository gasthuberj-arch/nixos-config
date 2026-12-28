defmodule StudioWeb.Router do
  use StudioWeb, :router

  pipeline :browser do
    plug :accepts, ["html"]
    plug :fetch_session
    plug :fetch_live_flash
    plug :put_root_layout, html: {StudioWeb.Layouts, :root}
    plug :protect_from_forgery
    plug :put_secure_browser_headers
  end

  pipeline :api do
    plug :accepts, ["json"]
  end

  scope "/", StudioWeb do
    pipe_through :api

    get "/healthz", HealthController, :index
  end

  scope "/", StudioWeb do
    get "/media/*path", MediaController, :show
  end

  scope "/", StudioWeb do
    pipe_through :browser

    live "/", ChatLive, :index
    live "/threads/:id", ChatLive, :show
  end
end
