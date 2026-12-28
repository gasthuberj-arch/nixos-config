defmodule StudioWeb.ConnCase do
  @moduledoc """
  Test case for controller and LiveView tests.
  """

  use ExUnit.CaseTemplate

  using do
    quote do
      @endpoint StudioWeb.Endpoint

      use StudioWeb, :verified_routes

      import Plug.Conn
      import Phoenix.ConnTest
      import Phoenix.LiveViewTest
      import StudioWeb.ConnCase
    end
  end

  setup _tags do
    {:ok, conn: Phoenix.ConnTest.build_conn()}
  end
end
