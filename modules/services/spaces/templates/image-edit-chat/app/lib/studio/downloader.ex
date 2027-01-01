defmodule Studio.Downloader do
  @moduledoc """
  GenServer managing single-flight model download state, PubSub broadcasts,
  rolling redacted logs, cancellation, and post-fetch `sd-server` catalog refresh.

  Subprocess execution and NDJSON decoding live behind the `Studio.HfBridge`
  behaviour seam so this module owns only concurrency and lifecycle state.
  """

  use GenServer
  require Logger

  alias Studio.{HfBridge, ModelCatalog, SdClient}

  @default_topic "downloader"
  @max_log_lines 200

  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name, __MODULE__)
    GenServer.start_link(__MODULE__, opts, name: name)
  end

  @doc "PubSub topic for downloader events."
  @spec topic() :: String.t()
  def topic, do: @default_topic

  @doc """
  Starts a background fetch for `preset`.

  Options:
  - `:token` — optional HF token passed only to the bridge adapter (never logged/persisted)
  - `:notify_to` — optional PID to receive `{:downloader_result, ref, {:ok, done} | {:error, reason}}`
  """
  @spec fetch_preset(GenServer.server(), map(), keyword()) ::
          {:ok, reference()} | {:error, :busy} | {:error, term()}
  def fetch_preset(server \\ __MODULE__, preset, opts \\ []) when is_map(preset) do
    GenServer.call(server, {:fetch_preset, preset, opts})
  end

  @doc "Cancels the active download if one is running."
  @spec cancel(GenServer.server()) :: :ok | {:error, :idle}
  def cancel(server \\ __MODULE__) do
    GenServer.call(server, :cancel)
  end

  @doc "Returns current downloader state snapshot (never includes HF token)."
  @spec status(GenServer.server()) :: map()
  def status(server \\ __MODULE__) do
    GenServer.call(server, :status)
  end

  @doc "Returns true if a download is currently in progress."
  @spec busy?(GenServer.server()) :: boolean()
  def busy?(server \\ __MODULE__) do
    GenServer.call(server, :busy?)
  end

  @doc """
  Read-only cache check delegated to `Studio.ModelCatalog.check_status/2` using
  this downloader's configured `Studio.HfBridge` adapter and options.
  """
  @spec check_status(GenServer.server(), [map()], keyword()) ::
          {:ok, map()} | {:error, term()}
  def check_status(server \\ __MODULE__, presets, opts \\ []) when is_list(presets) do
    cfg = GenServer.call(server, :config)
    ModelCatalog.check_status(presets, catalog_opts(cfg, opts))
  end

  @doc """
  Non-destructively syncs cached weights and writes `sd-server` recipes via
  `Studio.ModelCatalog.sync_recipes/2`.
  """
  @spec sync_recipes(GenServer.server(), [map()] | nil) ::
          {:ok, map()} | {:error, term()}
  def sync_recipes(server \\ __MODULE__, presets \\ nil) do
    cfg = GenServer.call(server, :config)
    ModelCatalog.sync_recipes(presets, catalog_opts(cfg, []))
  end

  # GenServer callbacks

  @impl true
  def init(opts) do
    Process.flag(:trap_exit, true)

    data_dir = Keyword.get(opts, :data_dir) || Application.fetch_env!(:studio, :data_dir)

    hf_home =
      Keyword.get(opts, :hf_home) || Application.get_env(:studio, :hf_home, "/cache/huggingface")

    sd_model_dir =
      Keyword.get(opts, :sd_model_dir) ||
        Application.get_env(:studio, :sd_model_dir) ||
        Path.join(data_dir, "sd-models")

    hf_bridge = Keyword.get(opts, :hf_bridge) || HfBridge.default()

    forwarded_opts =
      Keyword.take(opts, [:scripts_dir, :script_path, :python_bin])
      |> Keyword.merge(Keyword.get(opts, :hf_bridge_opts, []))

    sync_recipes_on_boot =
      Keyword.get_lazy(opts, :sync_recipes_on_boot, fn ->
        Application.get_env(:studio, :sync_recipes_on_boot, true)
      end)

    state = %{
      data_dir: data_dir,
      hf_home: hf_home,
      sd_model_dir: sd_model_dir,
      hf_bridge: hf_bridge,
      hf_bridge_opts: forwarded_opts,
      sd_client_opts: Keyword.get(opts, :sd_client_opts, []),
      pubsub: Keyword.get(opts, :pubsub, Studio.PubSub),
      topic: Keyword.get(opts, :topic, @default_topic),
      active_handle: nil,
      active_ref: nil,
      active_slug: nil,
      notify_to: nil,
      redaction_token: nil,
      progress: nil,
      last_done: nil,
      last_error: nil,
      log_lines: []
    }

    if sync_recipes_on_boot do
      send(self(), :sync_recipes_on_boot)
    end

    {:ok, state}
  end

  @impl true
  def handle_call(:config, _from, state) do
    cfg = Map.take(state, [:data_dir, :hf_home, :sd_model_dir, :hf_bridge, :hf_bridge_opts])
    {:reply, cfg, state}
  end

  def handle_call(:busy?, _from, state) do
    {:reply, not is_nil(state.active_handle), state}
  end

  def handle_call(:status, _from, state) do
    snapshot = %{
      busy: not is_nil(state.active_handle),
      active_preset: state.active_slug,
      progress: state.progress,
      last_error: state.last_error,
      logs: Enum.reverse(state.log_lines)
    }

    {:reply, snapshot, state}
  end

  def handle_call({:fetch_preset, _preset, _opts}, _from, %{active_handle: handle} = state)
      when not is_nil(handle) do
    {:reply, {:error, :busy}, state}
  end

  def handle_call({:fetch_preset, preset, opts}, _from, state) do
    slug = ModelCatalog.slug(preset)
    token = HfBridge.normalize_token(Keyword.get(opts, :token))
    notify_to = Keyword.get(opts, :notify_to)
    ref = make_ref()

    bridge_opts =
      state
      |> bridge_call_opts()
      |> then(fn base -> if token, do: Keyword.put(base, :token, token), else: base end)

    case state.hf_bridge.start_fetch(preset, self(), bridge_opts) do
      {:ok, handle} ->
        new_state = %{
          state
          | active_handle: handle,
            active_ref: ref,
            active_slug: slug,
            notify_to: notify_to,
            redaction_token: token,
            progress: %{preset: slug, percent: 0, bytes: 0, total: 0, rate: 0.0, rate_mbps: 0.0},
            last_done: nil,
            last_error: nil
        }

        broadcast(new_state, {:downloader, :started, slug})
        {:reply, {:ok, ref}, new_state}

      {:error, reason} ->
        {:reply, {:error, reason}, state}
    end
  end

  def handle_call(:cancel, _from, %{active_handle: nil} = state) do
    {:reply, {:error, :idle}, state}
  end

  def handle_call(:cancel, _from, state) do
    slug = state.active_slug
    ref = state.active_ref
    notify_to = state.notify_to
    handle = state.active_handle

    :ok = state.hf_bridge.cancel_fetch(handle)

    new_state = clear_active(state)
    broadcast(new_state, {:downloader, :cancelled, slug})

    if is_pid(notify_to) and is_reference(ref),
      do: send(notify_to, {:downloader_result, ref, {:error, :cancelled}})

    {:reply, :ok, new_state}
  end

  @impl true
  def handle_info({:hf_bridge, handle, {:line, raw_line}}, %{active_handle: handle} = state) do
    line = HfBridge.redact(to_string(raw_line), state.redaction_token)
    {:noreply, %{state | log_lines: prepend_log(state.log_lines, line)}}
  end

  def handle_info(
        {:hf_bridge, handle, {:event, %{"event" => event} = payload}},
        %{active_handle: handle} = state
      ) do
    {:noreply, handle_event(event, payload, state)}
  end

  def handle_info({:hf_bridge, handle, {:exit, exit_status}}, %{active_handle: handle} = state) do
    slug = state.active_slug
    ref = state.active_ref
    notify_to = state.notify_to

    new_state =
      if exit_status == 0 do
        refresh_sd_server(state.sd_client_opts)
        done = state.last_done || %{"slug" => slug}

        if is_pid(notify_to) and is_reference(ref),
          do: send(notify_to, {:downloader_result, ref, {:ok, done}})

        clear_active(state)
      else
        msg = state.last_error || "hf_fetch.py exited with status #{exit_status}"
        broadcast(state, {:downloader, :error, %{preset: slug, message: msg}})

        if is_pid(notify_to) and is_reference(ref),
          do: send(notify_to, {:downloader_result, ref, {:error, msg}})

        state |> clear_active() |> Map.put(:last_error, msg)
      end

    {:noreply, new_state}
  end

  def handle_info(:sync_recipes_on_boot, state) do
    cfg = Map.take(state, [:data_dir, :hf_home, :sd_model_dir, :hf_bridge, :hf_bridge_opts])
    sd_client_opts = state.sd_client_opts
    pubsub = state.pubsub
    topic = state.topic

    Task.start(fn ->
      case ModelCatalog.sync_recipes(nil, catalog_opts(cfg, [])) do
        {:ok, %{"synced" => synced} = summary} ->
          Logger.info(
            "Startup recipe sync complete: #{length(synced)} synced, #{length(summary["skipped"] || [])} skipped"
          )

          if synced != [] do
            refresh_sd_server(sd_client_opts)
          end

          Phoenix.PubSub.broadcast(pubsub, topic, {:downloader, :recipes_synced, summary})

        {:error, reason} ->
          Logger.warning("Startup recipe sync failed: #{inspect(reason)}")
      end
    end)

    {:noreply, state}
  end

  def handle_info(_msg, state), do: {:noreply, state}

  @impl true
  def terminate(_reason, %{active_handle: handle, hf_bridge: bridge}) when not is_nil(handle) do
    bridge.cancel_fetch(handle)
    :ok
  end

  def terminate(_reason, _state), do: :ok

  # Internal helpers

  defp handle_event("progress", payload, state) do
    bytes = payload["bytes"] || 0
    total = payload["total"] || 0
    rate = (payload["rate"] || 0.0) / 1
    rate_mbps = Float.round(rate / (1024 * 1024), 2)
    percent = if total > 0, do: min(100, round(bytes * 100 / total)), else: 0

    progress = %{
      preset: state.active_slug,
      slot: payload["slot"],
      repo_id: payload["repo_id"],
      file: payload["file"],
      file_index: payload["file_index"],
      file_count: payload["file_count"],
      bytes: bytes,
      total: total,
      rate: rate,
      rate_mbps: rate_mbps,
      eta_sec: payload["eta_sec"],
      percent: percent
    }

    broadcast(state, {:downloader, :progress, progress})
    %{state | progress: progress}
  end

  defp handle_event("done", payload, state) do
    done = %{
      slug: payload["slug"] || state.active_slug,
      recipe_path: payload["recipe_path"],
      files: payload["files"] || %{}
    }

    broadcast(state, {:downloader, :done, done})
    %{state | last_done: payload}
  end

  defp handle_event("error", payload, state) do
    msg = HfBridge.redact(to_string(payload["message"] || "download error"), state.redaction_token)
    %{state | last_error: msg}
  end

  defp handle_event(_other, payload, state) do
    broadcast(state, {:downloader, :event, payload})
    state
  end

  defp catalog_opts(cfg, extra_opts) do
    base = [
      hf_bridge: cfg.hf_bridge,
      hf_bridge_opts: cfg.hf_bridge_opts,
      data_dir: cfg.data_dir,
      hf_home: cfg.hf_home,
      sd_model_dir: cfg.sd_model_dir
    ]

    Keyword.merge(base, extra_opts)
  end

  defp bridge_call_opts(state) do
    Keyword.merge(state.hf_bridge_opts,
      data_dir: state.data_dir,
      hf_home: state.hf_home,
      sd_model_dir: state.sd_model_dir
    )
  end

  defp refresh_sd_server(sd_client_opts) do
    case SdClient.refresh_models(sd_client_opts) do
      {:ok, _} -> :ok
      {:error, reason} -> Logger.warning("sd-server model refresh failed: #{inspect(reason)}")
    end
  end

  defp clear_active(state) do
    %{
      state
      | active_handle: nil,
        active_ref: nil,
        active_slug: nil,
        notify_to: nil,
        redaction_token: nil,
        progress: nil
    }
  end

  defp prepend_log(logs, line), do: Enum.take([line | logs], @max_log_lines)

  defp broadcast(state, event), do: Phoenix.PubSub.broadcast(state.pubsub, state.topic, event)
end
