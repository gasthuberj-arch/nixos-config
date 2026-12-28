defmodule StudioWeb.ChatLive do
  @moduledoc """
  Placeholder LiveView for image-edit-chat. Full UI is implemented in issue #16.
  """

  use StudioWeb, :live_view

  @impl true
  def mount(_params, _session, socket) do
    {:ok, assign(socket, thread_id: nil)}
  end

  @impl true
  def handle_params(params, _uri, socket) do
    {:noreply, assign(socket, thread_id: params["id"])}
  end

  @impl true
  def render(assigns) do
    ~H"""
    <section class="mx-auto max-w-2xl px-6 py-16 text-zinc-100">
      <h1 class="text-2xl font-semibold tracking-tight">Image Edit Chat</h1>
      <p class="mt-2 text-sm text-zinc-400">
        Backend ready. LiveView chat UI lands in the next step.
      </p>
      <p :if={@thread_id} class="mt-4 text-xs text-zinc-500">
        Thread: {@thread_id}
      </p>
    </section>
    """
  end
end
