defmodule Studio.HfBridge.Fake do
  @moduledoc """
  In-memory `Studio.HfBridge` adapter for `async: true` ExUnit tests.

  Avoids writing fake Python scripts to disk. Configure per-instance behavior
  via `:hf_bridge_opts`:
  - `:check_status` — `(presets, opts) -> result`, `(presets) -> result`, or literal result
  - `:sync_recipes` — `(presets, opts) -> result`, `(presets) -> result`, or literal result
  - `:on_fetch` — `(preset, handle, emit, opts) -> any()` where `emit` sends
    `{:hf_bridge, handle, msg}` (redacting tokens when `:token` is passed)
  - `:fetch_events` — list of `{:line, str} | {:event, map} | {:exit, code}` tuples
  - `:hold` — when `true`, stays alive after emitting `:fetch_events` until `cancel_fetch/1`
  - `:on_cancel` — optional `(handle) -> any()` or `() -> any()`
  - `:notify_pid` — optional PID receiving `{:fake_hf_bridge, action, ...}` messages
  """

  @behaviour Studio.HfBridge

  alias Studio.{HfBridge, ModelCatalog}

  @impl true
  def check_status(presets, opts \\ []) when is_list(presets) do
    notify(opts, {:fake_hf_bridge, :check_status, presets, opts})

    case Keyword.get(opts, :check_status) do
      fun when is_function(fun, 2) -> fun.(presets, opts)
      fun when is_function(fun, 1) -> fun.(presets)
      {:ok, _} = ok -> ok
      {:error, _} = err -> err
      %{} = map -> {:ok, map}
      nil -> {:ok, default_status(presets)}
    end
  end

  @impl true
  def sync_recipes(presets, opts \\ []) when is_list(presets) do
    notify(opts, {:fake_hf_bridge, :sync_recipes, presets, opts})

    case Keyword.get(opts, :sync_recipes) do
      fun when is_function(fun, 2) -> fun.(presets, opts)
      fun when is_function(fun, 1) -> fun.(presets)
      {:ok, _} = ok -> ok
      {:error, _} = err -> err
      %{} = map -> {:ok, map}
      nil -> {:ok, %{"synced" => [], "skipped" => []}}
    end
  end

  @impl true
  def start_fetch(preset, caller, opts \\ []) when is_map(preset) and is_pid(caller) do
    notify(opts, {:fake_hf_bridge, :start_fetch, preset, opts})

    case Keyword.get(opts, :start_fetch_error) do
      nil ->
        token = HfBridge.normalize_token(Keyword.get(opts, :token))
        on_fetch = Keyword.get(opts, :on_fetch)
        fetch_events = Keyword.get(opts, :fetch_events, [])
        hold? = Keyword.get(opts, :hold, false)
        on_cancel = Keyword.get(opts, :on_cancel)
        notify_pid = Keyword.get(opts, :notify_pid)

        runner =
          spawn_link(fn ->
            handle = self()

            emit = fn
              {:line, line} ->
                send(caller, {:hf_bridge, handle, {:line, HfBridge.redact(line, token)}})

              {:event, %{} = event} ->
                send(caller, {:hf_bridge, handle, {:event, redact_event(event, token)}})

              {:exit, status} ->
                send(caller, {:hf_bridge, handle, {:exit, status}})
            end

            run_fake_fetch(preset, handle, emit, opts, on_fetch, fetch_events, hold?, on_cancel, notify_pid)
          end)

        {:ok, runner}

      reason ->
        {:error, reason}
    end
  end

  @impl true
  def cancel_fetch(runner) when is_pid(runner) do
    if Process.alive?(runner) do
      ref = make_ref()
      mon = Process.monitor(runner)
      send(runner, {:fake_hf_cancel, self(), ref})

      receive do
        {:fake_hf_cancelled, ^ref} ->
          Process.demonitor(mon, [:flush])
          :ok

        {:DOWN, ^mon, :process, ^runner, _reason} ->
          :ok
      after
        2_000 ->
          Process.demonitor(mon, [:flush])
          Process.exit(runner, :kill)
          :ok
      end
    else
      :ok
    end
  end

  def cancel_fetch(_), do: :ok

  defp run_fake_fetch(preset, handle, emit, opts, on_fetch, fetch_events, hold?, on_cancel, notify_pid) do
    if is_function(on_fetch, 4) do
      on_fetch.(preset, handle, emit, opts)
    else
      Enum.each(fetch_events, emit)

      unless hold? or Enum.any?(fetch_events, &match?({:exit, _}, &1)) do
        slug = ModelCatalog.slug(preset)
        emit.({:event, %{"event" => "done", "slug" => slug, "recipe_path" => "", "files" => %{}}})
        emit.({:exit, 0})
      end
    end

    if hold? do
      receive do
        {:fake_hf_cancel, from, ref} ->
          if is_pid(notify_pid), do: send(notify_pid, {:fake_hf_bridge, :cancel_fetch, handle})
          invoke_on_cancel(on_cancel, handle)
          send(from, {:fake_hf_cancelled, ref})
      end
    else
      receive do
        {:fake_hf_cancel, from, ref} ->
          if is_pid(notify_pid), do: send(notify_pid, {:fake_hf_bridge, :cancel_fetch, handle})
          invoke_on_cancel(on_cancel, handle)
          send(from, {:fake_hf_cancelled, ref})
      after
        0 -> :ok
      end
    end
  end

  defp invoke_on_cancel(fun, handle) when is_function(fun, 1), do: fun.(handle)
  defp invoke_on_cancel(fun, _handle) when is_function(fun, 0), do: fun.()
  defp invoke_on_cancel(_, _), do: :ok

  defp default_status(presets) do
    Map.new(presets, fn preset ->
      slug = ModelCatalog.slug(preset)
      {slug, %{slug: slug, name: preset["name"] || slug, cached: false, components: []}}
    end)
  end

  defp redact_event(event, nil), do: event

  defp redact_event(event, token) do
    Map.new(event, fn
      {"message", msg} when is_binary(msg) -> {"message", HfBridge.redact(msg, token)}
      pair -> pair
    end)
  end

  defp notify(opts, msg) do
    if pid = Keyword.get(opts, :notify_pid) do
      if is_pid(pid), do: send(pid, msg)
    end
  end
end
