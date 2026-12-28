defmodule Studio.Downloader do
  @moduledoc """
  GenServer wrapping `scripts/hf_fetch.py` over an Erlang Port.

  Parses NDJSON progress events, maintains a rolling redacted log buffer,
  broadcasts download updates over `Phoenix.PubSub`, passes optional HF tokens
  strictly through the child process environment (never logged/persisted), and
  refreshes `sd-server`'s model catalog after a successful fetch.
  """

  use GenServer
  require Logger

  alias Studio.{Presets, SdClient}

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
  Starts a background `--fetch` for `preset`.

  Options:
  - `:token` — optional HF token passed only via `HF_TOKEN` Port env
  - `:notify_to` — optional PID to receive `{:downloader_result, ref, {:ok, done} | {:error, reason}}`
  """
  @spec fetch_preset(GenServer.server(), map(), keyword()) ::
          {:ok, reference()} | {:error, :busy}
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
  Read-only cache check invoking `scripts/hf_fetch.py --status`.

  Returns `{:ok, %{slug => %{name: ..., slug: ..., cached: bool, components: [...]}}}`.
  """
  @spec check_status(GenServer.server(), [map()], keyword()) ::
          {:ok, map()} | {:error, term()}
  def check_status(server \\ __MODULE__, presets, opts \\ []) when is_list(presets) do
    cfg = GenServer.call(server, :config)
    run_status_cmd(cfg, presets, opts)
  end

  @doc """
  Non-destructively symlinks cached weights and writes `sd-server` recipes for
  `presets` (defaults to `Studio.Presets.list/1`) via `hf_fetch.py --sync-recipes`.
  """
  @spec sync_recipes(GenServer.server(), [map()] | nil) ::
          {:ok, map()} | {:error, term()}
  def sync_recipes(server \\ __MODULE__, presets \\ nil) do
    cfg = GenServer.call(server, :config)
    presets = presets || Presets.list(data_dir: cfg.data_dir)
    run_sync_recipes_cmd(cfg, presets)
  end

  # GenServer callbacks

  @impl true
  def init(opts) do
    Process.flag(:trap_exit, true)

    data_dir = Keyword.get(opts, :data_dir) || Application.fetch_env!(:studio, :data_dir)
    hf_home = Keyword.get(opts, :hf_home) || Application.get_env(:studio, :hf_home, "/cache/huggingface")
    sd_model_dir =
      Keyword.get(opts, :sd_model_dir) ||
        Application.get_env(:studio, :sd_model_dir) ||
        Path.join(data_dir, "sd-models")

    scripts_dir =
      Keyword.get(opts, :scripts_dir) ||
        Application.get_env(:studio, :scripts_dir, Path.expand("../../scripts", __DIR__))

    script_path = Keyword.get(opts, :script_path) || Path.join(scripts_dir, "hf_fetch.py")
    python_bin = Keyword.get(opts, :python_bin) || System.find_executable("python3") || "python3"

    sync_recipes_on_boot =
      Keyword.get_lazy(opts, :sync_recipes_on_boot, fn ->
        Application.get_env(:studio, :sync_recipes_on_boot, true)
      end)

    state = %{
      data_dir: data_dir,
      hf_home: hf_home,
      sd_model_dir: sd_model_dir,
      python_bin: python_bin,
      script_path: script_path,
      sd_client_opts: Keyword.get(opts, :sd_client_opts, []),
      pubsub: Keyword.get(opts, :pubsub, Studio.PubSub),
      topic: Keyword.get(opts, :topic, @default_topic),
      os_port: nil,
      active_ref: nil,
      active_slug: nil,
      active_tmp: nil,
      notify_to: nil,
      redaction_token: nil,
      progress: nil,
      last_done: nil,
      last_error: nil,
      line_buf: "",
      log_lines: []
    }

    if sync_recipes_on_boot do
      send(self(), :sync_recipes_on_boot)
    end

    {:ok, state}
  end

  @impl true
  def handle_call(:config, _from, state) do
    cfg = Map.take(state, [:data_dir, :hf_home, :sd_model_dir, :python_bin, :script_path])
    {:reply, cfg, state}
  end

  def handle_call(:busy?, _from, state) do
    {:reply, is_port(state.os_port), state}
  end

  def handle_call(:status, _from, state) do
    snapshot = %{
      busy: is_port(state.os_port),
      active_preset: state.active_slug,
      progress: state.progress,
      last_error: state.last_error,
      logs: Enum.reverse(state.log_lines)
    }

    {:reply, snapshot, state}
  end

  def handle_call({:fetch_preset, _preset, _opts}, _from, %{os_port: port} = state)
      when is_port(port) do
    {:reply, {:error, :busy}, state}
  end

  def handle_call({:fetch_preset, preset, opts}, _from, state) do
    slug = Presets.slug(preset)
    token = normalize_token(Keyword.get(opts, :token))
    notify_to = Keyword.get(opts, :notify_to)
    ref = make_ref()

    tmp_file = write_temp_json!(state.data_dir, "fetch_#{slug}", preset)

    env =
      [
        {~c"DATA_DIR", to_charlist(state.data_dir)},
        {~c"HF_HOME", to_charlist(state.hf_home)},
        {~c"HF_XET_HIGH_PERFORMANCE", ~c"1"},
        {~c"SD_MODEL_DIR", to_charlist(state.sd_model_dir)}
      ] ++ if(token, do: [{~c"HF_TOKEN", to_charlist(token)}], else: [])

    args = [
      state.script_path,
      "--fetch",
      tmp_file,
      "--data-dir",
      state.data_dir,
      "--hf-home",
      state.hf_home,
      "--model-dir",
      state.sd_model_dir
    ]

    port =
      Port.open({:spawn_executable, state.python_bin}, [
        :binary,
        :exit_status,
        :stderr_to_stdout,
        {:args, args},
        {:env, env}
      ])

    new_state = %{
      state
      | os_port: port,
        active_ref: ref,
        active_slug: slug,
        active_tmp: tmp_file,
        notify_to: notify_to,
        redaction_token: token,
        progress: %{preset: slug, percent: 0, bytes: 0, total: 0, rate: 0.0, rate_mbps: 0.0},
        last_done: nil,
        last_error: nil,
        line_buf: ""
    }

    broadcast(new_state, {:downloader, :started, slug})
    {:reply, {:ok, ref}, new_state}
  end

  def handle_call(:cancel, _from, %{os_port: nil} = state) do
    {:reply, {:error, :idle}, state}
  end

  def handle_call(:cancel, _from, state) do
    slug = state.active_slug
    ref = state.active_ref
    notify_to = state.notify_to
    tmp = state.active_tmp

    safe_close_port(state.os_port)
    if tmp, do: File.rm(tmp)

    new_state = clear_active(state)
    broadcast(new_state, {:downloader, :cancelled, slug})
    if is_pid(notify_to) and is_reference(ref), do: send(notify_to, {:downloader_result, ref, {:error, :cancelled}})

    {:reply, :ok, new_state}
  end

  @impl true
  def handle_info({port, {:data, chunk}}, %{os_port: port} = state) do
    {lines, rest} = split_lines(state.line_buf <> chunk)
    new_state = Enum.reduce(lines, %{state | line_buf: rest}, &process_line/2)
    {:noreply, new_state}
  end

  def handle_info({port, {:exit_status, exit_status}}, %{os_port: port} = state) do
    state =
      if state.line_buf != "" do
        process_line(state.line_buf, %{state | line_buf: ""})
      else
        state
      end

    if state.active_tmp, do: File.rm(state.active_tmp)
    slug = state.active_slug
    ref = state.active_ref
    notify_to = state.notify_to

    new_state =
      if exit_status == 0 do
        refresh_sd_server(state.sd_client_opts)
        done = state.last_done || %{"slug" => slug}
        if is_pid(notify_to) and is_reference(ref), do: send(notify_to, {:downloader_result, ref, {:ok, done}})
        clear_active(state)
      else
        msg = state.last_error || "hf_fetch.py exited with status #{exit_status}"
        broadcast(state, {:downloader, :error, %{preset: slug, message: msg}})
        if is_pid(notify_to) and is_reference(ref), do: send(notify_to, {:downloader_result, ref, {:error, msg}})
        state |> clear_active() |> Map.put(:last_error, msg)
      end

    {:noreply, new_state}
  end

  def handle_info(:sync_recipes_on_boot, state) do
    cfg = Map.take(state, [:data_dir, :hf_home, :sd_model_dir, :python_bin, :script_path])
    sd_client_opts = state.sd_client_opts
    pubsub = state.pubsub
    topic = state.topic

    Task.start(fn ->
      presets = Presets.list(data_dir: cfg.data_dir)

      case run_sync_recipes_cmd(cfg, presets) do
        {:ok, %{"synced" => synced} = summary} ->
          Logger.info("Startup recipe sync complete: #{length(synced)} synced, #{length(summary["skipped"] || [])} skipped")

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
  def terminate(_reason, state) do
    if is_port(state.os_port), do: safe_close_port(state.os_port)
    if state.active_tmp, do: File.rm(state.active_tmp)
    :ok
  end

  # Internal helpers

  defp process_line(raw_line, state) do
    line = redact(raw_line, state.redaction_token)
    logs = prepend_log(state.log_lines, line)
    state = %{state | log_lines: logs}

    case Jason.decode(line) do
      {:ok, %{"event" => event} = payload} ->
        handle_event(event, payload, state)

      _ ->
        state
    end
  end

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
    msg = redact(to_string(payload["message"] || "download error"), state.redaction_token)
    %{state | last_error: msg}
  end

  defp handle_event(_other, payload, state) do
    broadcast(state, {:downloader, :event, payload})
    state
  end

  defp run_status_cmd(cfg, presets, opts) do
    token = normalize_token(Keyword.get(opts, :token))
    tmp_file = write_temp_json!(cfg.data_dir, "status", presets)

    env =
      [
        {"DATA_DIR", cfg.data_dir},
        {"HF_HOME", cfg.hf_home}
      ] ++ if(token, do: [{"HF_TOKEN", token}], else: [])

    args = [cfg.script_path, "--status", tmp_file, "--data-dir", cfg.data_dir, "--hf-home", cfg.hf_home]

    try do
      case System.cmd(cfg.python_bin, args, env: env, stderr_to_stdout: true) do
        {output, 0} ->
          {:ok, parse_status_output(output, presets)}

        {output, code} ->
          {:error, {:status_failed, code, redact(String.trim(output), token)}}
      end
    after
      File.rm(tmp_file)
    end
  end

  defp run_sync_recipes_cmd(cfg, presets) do
    tmp_file = write_temp_json!(cfg.data_dir, "sync_recipes", presets)

    env = [
      {"DATA_DIR", cfg.data_dir},
      {"HF_HOME", cfg.hf_home},
      {"SD_MODEL_DIR", cfg.sd_model_dir}
    ]

    args = [
      cfg.script_path,
      "--sync-recipes",
      tmp_file,
      "--data-dir",
      cfg.data_dir,
      "--hf-home",
      cfg.hf_home,
      "--model-dir",
      cfg.sd_model_dir
    ]

    try do
      case System.cmd(cfg.python_bin, args, env: env, stderr_to_stdout: true) do
        {output, 0} ->
          {:ok, parse_sync_recipes_output(output)}

        {output, code} ->
          {:error, {:sync_recipes_failed, code, String.trim(output)}}
      end
    after
      File.rm(tmp_file)
    end
  end

  defp parse_sync_recipes_output(output) do
    output
    |> String.split("\n", trim: true)
    |> Enum.reduce(%{"synced" => [], "skipped" => []}, fn line, acc ->
      case Jason.decode(line) do
        {:ok, %{"event" => "done"} = ev} ->
          %{
            "synced" => ev["synced"] || [],
            "skipped" => ev["skipped"] || []
          }

        _ ->
          acc
      end
    end)
  end

  defp parse_status_output(output, presets) do
    initial =
      Map.new(presets, fn preset ->
        slug = Presets.slug(preset)
        {slug, %{slug: slug, name: preset["name"] || slug, cached: false, components: []}}
      end)

    output
    |> String.split("\n", trim: true)
    |> Enum.reduce(initial, fn line, acc ->
      case Jason.decode(line) do
        {:ok, %{"event" => "cache", "preset" => slug} = ev} ->
          comp = %{
            slot: ev["slot"],
            repo_id: ev["repo_id"],
            file: ev["file"],
            hit: ev["hit"] == true,
            bytes: ev["bytes"] || 0,
            partial_bytes: ev["partial_bytes"] || 0
          }

          Map.update(
            acc,
            slug,
            %{slug: slug, name: slug, cached: false, components: [comp]},
            fn entry -> %{entry | components: entry.components ++ [comp]} end
          )

        {:ok, %{"event" => "done", "presets" => summaries}} when is_list(summaries) ->
          Enum.reduce(summaries, acc, fn item, inner ->
            slug = item["slug"]

            Map.update(
              inner,
              slug,
              %{slug: slug, name: item["name"] || slug, cached: item["cached"] == true, components: []},
              fn entry -> %{entry | name: item["name"] || entry.name, cached: item["cached"] == true} end
            )
          end)

        _ ->
          acc
      end
    end)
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
      | os_port: nil,
        active_ref: nil,
        active_slug: nil,
        active_tmp: nil,
        notify_to: nil,
        redaction_token: nil,
        progress: nil,
        line_buf: ""
    }
  end

  defp write_temp_json!(data_dir, prefix, payload) do
    tmp_dir = Path.join(data_dir, "tmp")
    File.mkdir_p!(tmp_dir)
    rand = Base.url_encode64(:crypto.strong_rand_bytes(8), padding: false)
    path = Path.join(tmp_dir, ".#{prefix}_#{rand}.json")
    File.write!(path, Jason.encode!(payload))
    path
  end

  defp redact(text, token) when is_binary(token) and byte_size(token) >= 4 do
    String.replace(text, token, "[REDACTED]")
  end

  defp redact(text, _token), do: text

  defp normalize_token(nil), do: nil

  defp normalize_token(token) when is_binary(token) do
    trimmed = String.trim(token)
    if trimmed == "", do: nil, else: trimmed
  end

  defp normalize_token(_), do: nil

  defp split_lines(buffer) do
    parts = String.split(buffer, "\n")
    {complete, [rest]} = Enum.split(parts, length(parts) - 1)
    {Enum.map(complete, &String.trim_trailing(&1, "\r")), rest}
  end

  defp prepend_log(logs, line), do: Enum.take([line | logs], @max_log_lines)

  defp broadcast(state, event), do: Phoenix.PubSub.broadcast(state.pubsub, state.topic, event)

  defp safe_close_port(port) do
    case Port.info(port, :os_pid) do
      {:os_pid, os_pid} ->
        System.cmd("kill", ["-TERM", to_string(os_pid)], stderr_to_stdout: true)

      _ ->
        :ok
    end

    Port.close(port)
  rescue
    _ -> :ok
  end
end
