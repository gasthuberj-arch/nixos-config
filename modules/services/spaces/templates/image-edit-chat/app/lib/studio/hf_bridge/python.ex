defmodule Studio.HfBridge.Python do
  @moduledoc """
  Production `Studio.HfBridge` adapter wrapping `scripts/hf_fetch.py`.

  Owns all subprocess details: temporary preset JSON files (cleaned up in
  `after`), `HF_TOKEN` injection strictly via child environment, line buffering,
  token redaction, NDJSON decoding, and `SIGTERM` + `Port.close/1` cancellation.
  """

  @behaviour Studio.HfBridge

  alias Studio.{HfBridge, ModelCatalog}

  @impl true
  def check_status(presets, opts \\ []) when is_list(presets) do
    cfg = resolve_cfg(opts)
    token = HfBridge.normalize_token(Keyword.get(opts, :token))
    tmp_file = write_temp_json!(cfg.data_dir, "status", presets)

    env =
      [
        {"DATA_DIR", cfg.data_dir},
        {"HF_HOME", cfg.hf_home}
      ] ++ if(token, do: [{"HF_TOKEN", token}], else: [])

    args = [
      cfg.script_path,
      "--status",
      tmp_file,
      "--data-dir",
      cfg.data_dir,
      "--hf-home",
      cfg.hf_home
    ]

    try do
      case System.cmd(cfg.python_bin, args, env: env, stderr_to_stdout: true) do
        {output, 0} ->
          {:ok, parse_status_output(output, presets)}

        {output, code} ->
          {:error, {:status_failed, code, HfBridge.redact(String.trim(output), token)}}
      end
    after
      File.rm(tmp_file)
    end
  end

  @impl true
  def sync_recipes(presets, opts \\ []) when is_list(presets) do
    cfg = resolve_cfg(opts)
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

  @impl true
  def start_fetch(preset, caller, opts \\ []) when is_map(preset) and is_pid(caller) do
    cfg = resolve_cfg(opts)
    token = HfBridge.normalize_token(Keyword.get(opts, :token))
    slug = ModelCatalog.slug(preset)
    ready_ref = make_ref()
    parent = self()

    runner =
      spawn_link(fn ->
        Process.flag(:trap_exit, true)
        init_and_run_fetch(parent, ready_ref, caller, cfg, slug, preset, token)
      end)

    receive do
      {:hf_bridge_ready, ^ready_ref, :ok} ->
        {:ok, runner}

      {:hf_bridge_ready, ^ready_ref, {:error, reason}} ->
        {:error, reason}
    after
      5_000 ->
        cancel_fetch(runner)
        {:error, :start_timeout}
    end
  end

  @impl true
  def cancel_fetch(runner) when is_pid(runner) do
    if Process.alive?(runner) do
      ref = make_ref()
      mon = Process.monitor(runner)
      send(runner, {:hf_bridge_cancel, self(), ref})

      receive do
        {:hf_bridge_cancelled, ^ref} ->
          Process.demonitor(mon, [:flush])
          :ok

        {:DOWN, ^mon, :process, ^runner, _reason} ->
          :ok
      after
        5_000 ->
          Process.demonitor(mon, [:flush])
          Process.exit(runner, :kill)
          :ok
      end
    else
      :ok
    end
  end

  def cancel_fetch(_), do: :ok

  # Linked port runner

  defp init_and_run_fetch(parent, ready_ref, caller, cfg, slug, preset, token) do
    tmp_file = write_temp_json!(cfg.data_dir, "fetch_#{slug}", preset)

    env =
      [
        {~c"DATA_DIR", to_charlist(cfg.data_dir)},
        {~c"HF_HOME", to_charlist(cfg.hf_home)},
        {~c"HF_XET_HIGH_PERFORMANCE", ~c"1"},
        {~c"SD_MODEL_DIR", to_charlist(cfg.sd_model_dir)}
      ] ++ if(token, do: [{~c"HF_TOKEN", to_charlist(token)}], else: [])

    args = [
      cfg.script_path,
      "--fetch",
      tmp_file,
      "--data-dir",
      cfg.data_dir,
      "--hf-home",
      cfg.hf_home,
      "--model-dir",
      cfg.sd_model_dir
    ]

    try do
      port =
        Port.open({:spawn_executable, cfg.python_bin}, [
          :binary,
          :exit_status,
          :stderr_to_stdout,
          {:args, args},
          {:env, env}
        ])

      send(parent, {:hf_bridge_ready, ready_ref, :ok})
      fetch_loop(port, caller, tmp_file, token, "")
    rescue
      err ->
        File.rm(tmp_file)
        send(parent, {:hf_bridge_ready, ready_ref, {:error, Exception.message(err)}})
    end
  end

  defp fetch_loop(port, caller, tmp_file, token, line_buf) do
    receive do
      {^port, {:data, chunk}} ->
        {lines, rest} = split_lines(line_buf <> chunk)
        Enum.each(lines, &emit_line(caller, &1, token))
        fetch_loop(port, caller, tmp_file, token, rest)

      {^port, {:exit_status, exit_status}} ->
        if line_buf != "", do: emit_line(caller, line_buf, token)
        File.rm(tmp_file)
        send(caller, {:hf_bridge, self(), {:exit, exit_status}})

      {:hf_bridge_cancel, from, ref} ->
        safe_close_port(port)
        File.rm(tmp_file)
        send(from, {:hf_bridge_cancelled, ref})

      {:EXIT, _from, _reason} ->
        safe_close_port(port)
        File.rm(tmp_file)
    end
  end

  defp emit_line(caller, raw_line, token) do
    line = HfBridge.redact(raw_line, token)
    send(caller, {:hf_bridge, self(), {:line, line}})

    case Jason.decode(line) do
      {:ok, %{"event" => _} = payload} ->
        send(caller, {:hf_bridge, self(), {:event, payload}})

      _ ->
        :ok
    end
  end

  # Parsing & config helpers

  defp resolve_cfg(opts) do
    data_dir = Keyword.get(opts, :data_dir) || Application.fetch_env!(:studio, :data_dir)

    hf_home =
      Keyword.get(opts, :hf_home) || Application.get_env(:studio, :hf_home, "/cache/huggingface")

    sd_model_dir =
      Keyword.get(opts, :sd_model_dir) ||
        Application.get_env(:studio, :sd_model_dir) ||
        Path.join(data_dir, "sd-models")

    scripts_dir =
      Keyword.get(opts, :scripts_dir) ||
        Application.get_env(:studio, :scripts_dir) ||
        Path.expand("../../../../scripts", __DIR__)

    script_path = Keyword.get(opts, :script_path) || Path.join(scripts_dir, "hf_fetch.py")
    python_bin = Keyword.get(opts, :python_bin) || System.find_executable("python3") || "python3"

    %{
      data_dir: data_dir,
      hf_home: hf_home,
      sd_model_dir: sd_model_dir,
      script_path: script_path,
      python_bin: python_bin
    }
  end

  defp parse_status_output(output, presets) do
    initial =
      Map.new(presets, fn preset ->
        slug = ModelCatalog.slug(preset)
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
              %{
                slug: slug,
                name: item["name"] || slug,
                cached: item["cached"] == true,
                components: []
              },
              fn entry ->
                %{entry | name: item["name"] || entry.name, cached: item["cached"] == true}
              end
            )
          end)

        _ ->
          acc
      end
    end)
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

  defp write_temp_json!(data_dir, prefix, payload) do
    tmp_dir = Path.join(data_dir, "tmp")
    File.mkdir_p!(tmp_dir)
    rand = Base.url_encode64(:crypto.strong_rand_bytes(8), padding: false)
    path = Path.join(tmp_dir, ".#{prefix}_#{rand}.json")
    File.write!(path, Jason.encode!(payload))
    path
  end

  defp split_lines(buffer) do
    parts = String.split(buffer, "\n")
    {complete, [rest]} = Enum.split(parts, length(parts) - 1)
    {Enum.map(complete, &String.trim_trailing(&1, "\r")), rest}
  end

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
