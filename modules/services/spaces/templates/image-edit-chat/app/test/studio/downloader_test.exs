defmodule Studio.DownloaderTest do
  use ExUnit.Case, async: true

  alias Studio.Downloader

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_downloader_#{System.unique_integer([:positive])}")
    File.mkdir_p!(tmp)
    on_exit(fn -> File.rm_rf!(tmp) end)
    %{tmp: tmp}
  end

  defp sample_preset do
    %{
      "name" => "Test Preset",
      "mode" => "both",
      "model_repo" => "org/model",
      "model_file" => "model.gguf",
      "steps" => 4,
      "cfg_scale" => 1.0,
      "guidance" => 0.0,
      "sampler" => "euler"
    }
  end

  test "parses NDJSON progress, passes HF_TOKEN only via env, redacts it, and refreshes sd-server", %{
    tmp: tmp
  } do
    env_capture = Path.join(tmp, "env.txt")
    fake_script = Path.join(tmp, "fake_hf_fetch.py")

    File.write!(fake_script, """
    import json, os, sys
    tok = os.environ.get("HF_TOKEN", "")
    with open(#{inspect(env_capture)}, "w") as f:
        f.write(tok)
    print(json.dumps({"event": "resolving", "preset": "test-preset", "slot": "diffusion_model", "repo_id": "org/model", "hint": "model.gguf"}), flush=True)
    print(f"debug token leak {tok}", flush=True)
    print(json.dumps({"event": "progress", "slot": "diffusion_model", "repo_id": "org/model", "file": "model.gguf", "bytes": 5242880, "total": 10485760, "rate": 2097152.0}), flush=True)
    print(json.dumps({"event": "done", "slug": "test-preset", "recipe_path": "/data/sd-models/recipes/test-preset.json", "files": {"diffusion_model": "/data/sd-models/diffusion_models/model.gguf"}}), flush=True)
    """)

    test_pid = self()
    topic = "downloader_test_#{System.unique_integer([:positive])}"
    Phoenix.PubSub.subscribe(Studio.PubSub, topic)

    plug = fn conn ->
      send(test_pid, {:refreshed, conn.method, conn.request_path})
      Req.Test.json(conn, %{"ok" => true})
    end

    name = :"downloader_#{System.unique_integer([:positive])}"
    secret_tok = "hf_super_secret_token_xyz"

    start_supervised!(
      {Downloader,
       name: name,
       data_dir: tmp,
       hf_home: Path.join(tmp, "hf"),
       python_bin: System.find_executable("python3"),
       script_path: fake_script,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false],
       topic: topic}
    )

    {:ok, ref} =
      Downloader.fetch_preset(name, sample_preset(), token: secret_tok, notify_to: self())

    assert_receive {:downloader, :progress, progress}, 2000
    assert progress.percent == 50
    assert_in_delta progress.rate_mbps, 2.0, 0.05

    assert_receive {:downloader, :done, done}, 2000
    assert done.slug == "test-preset"

    assert_receive {:downloader_result, ^ref, {:ok, result}}, 2000
    assert result["slug"] == "test-preset"

    assert_receive {:refreshed, "POST", "/sdcpp/v1/models/refresh"}, 2000

    # Token reached Python strictly via env
    assert File.read!(env_capture) == secret_tok

    # Token never appears in Downloader status or rolling logs
    status = Downloader.status(name)
    refute status.busy
    refute inspect(status) =~ secret_tok
    assert Enum.any?(status.logs, &String.contains?(&1, "[REDACTED]"))
  end

  test "cancels active download cleanly", %{tmp: tmp} do
    fake_script = Path.join(tmp, "slow_fetch.py")

    File.write!(fake_script, """
    import json, time
    print(json.dumps({"event": "progress", "slot": "diffusion_model", "repo_id": "org/model", "file": "model.gguf", "bytes": 100, "total": 1000, "rate": 10.0}), flush=True)
    time.sleep(30)
    """)

    topic = "downloader_cancel_#{System.unique_integer([:positive])}"
    Phoenix.PubSub.subscribe(Studio.PubSub, topic)

    name = :"downloader_cancel_#{System.unique_integer([:positive])}"

    start_supervised!(
      {Downloader,
       name: name,
       data_dir: tmp,
       hf_home: Path.join(tmp, "hf"),
       python_bin: System.find_executable("python3"),
       script_path: fake_script,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: fn c -> Req.Test.json(c, %{}) end, retry: false],
       topic: topic}
    )

    {:ok, ref} = Downloader.fetch_preset(name, sample_preset(), notify_to: self())
    assert_receive {:downloader, :progress, _}, 2000
    assert Downloader.status(name).busy

    assert :ok = Downloader.cancel(name)
    assert_receive {:downloader, :cancelled, "test-preset"}, 2000
    assert_receive {:downloader_result, ^ref, {:error, :cancelled}}, 2000
    refute Downloader.status(name).busy
  end

  test "reports read-only cache status from hf_fetch.py --status", %{tmp: tmp} do
    fake_script = Path.join(tmp, "status_fetch.py")

    File.write!(fake_script, """
    import json, sys
    assert "--status" in sys.argv
    print(json.dumps({"event": "cache", "preset": "test-preset", "slot": "diffusion_model", "repo_id": "org/model", "file": "model.gguf", "hit": True, "bytes": 1234, "partial_bytes": 0}), flush=True)
    print(json.dumps({"event": "done", "presets": [{"slug": "test-preset", "name": "Test Preset", "cached": True}]}), flush=True)
    """)

    name = :"downloader_status_#{System.unique_integer([:positive])}"

    start_supervised!(
      {Downloader,
       name: name,
       data_dir: tmp,
       hf_home: Path.join(tmp, "hf"),
       python_bin: System.find_executable("python3"),
       script_path: fake_script}
    )

    assert {:ok, status_map} = Downloader.check_status(name, [sample_preset()])
    assert status_map["test-preset"].cached == true
    assert [%{slot: "diffusion_model", hit: true, bytes: 1234}] = status_map["test-preset"].components
  end

  test "traps exits, syncs recipes via --sync-recipes, and supports non-blocking boot sync", %{tmp: tmp} do
    fake_script = Path.join(tmp, "sync_fetch.py")

    File.write!(fake_script, """
    import json, sys
    assert "--sync-recipes" in sys.argv
    idx = sys.argv.index("--sync-recipes")
    presets = json.load(open(sys.argv[idx + 1]))
    names = [p["name"] for p in presets]
    assert len(names) >= 1
    print(json.dumps({"event": "done", "synced": ["my-cached-preset"], "skipped": ["missing-preset"]}), flush=True)
    """)

    topic = "downloader_sync_#{System.unique_integer([:positive])}"
    Phoenix.PubSub.subscribe(Studio.PubSub, topic)
    test_pid = self()

    plug = fn conn ->
      send(test_pid, {:boot_refreshed, conn.request_path})
      Req.Test.json(conn, %{"ok" => true})
    end

    name = :"downloader_sync_#{System.unique_integer([:positive])}"

    pid =
      start_supervised!(
        {Downloader,
         name: name,
         data_dir: tmp,
         hf_home: Path.join(tmp, "hf"),
         python_bin: System.find_executable("python3"),
         script_path: fake_script,
         sync_recipes_on_boot: true,
         sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false],
         topic: topic}
      )

    assert {:trap_exit, true} = Process.info(pid, :trap_exit)

    assert_receive {:downloader, :recipes_synced, %{"synced" => ["my-cached-preset"], "skipped" => ["missing-preset"]}},
                   2000

    assert_receive {:boot_refreshed, "/sdcpp/v1/models/refresh"}, 2000

    assert {:ok, %{"synced" => ["my-cached-preset"], "skipped" => ["missing-preset"]}} =
             Downloader.sync_recipes(name, [sample_preset()])
  end
end
