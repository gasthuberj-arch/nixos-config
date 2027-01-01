defmodule Studio.DownloaderTest do
  use ExUnit.Case, async: true

  alias Studio.{Downloader, HfBridge}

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

  test "processes bridge events, passes token via opts, redacts logs, and refreshes sd-server", %{
    tmp: tmp
  } do
    test_pid = self()
    topic = "downloader_test_#{System.unique_integer([:positive])}"
    Phoenix.PubSub.subscribe(Studio.PubSub, topic)

    plug = fn conn ->
      send(test_pid, {:refreshed, conn.method, conn.request_path})
      Req.Test.json(conn, %{"ok" => true})
    end

    name = :"downloader_#{System.unique_integer([:positive])}"
    secret_tok = "hf_super_secret_token_xyz"

    bridge_opts = [
      notify_pid: test_pid,
      fetch_events: [
        {:line, "debug token leak #{secret_tok}"},
        {:event,
         %{
           "event" => "progress",
           "slot" => "diffusion_model",
           "repo_id" => "org/model",
           "file" => "model.gguf",
           "bytes" => 5_242_880,
           "total" => 10_485_760,
           "rate" => 2_097_152.0
         }},
        {:event,
         %{
           "event" => "done",
           "slug" => "test-preset",
           "recipe_path" => "/data/sd-models/recipes/test-preset.json",
           "files" => %{"diffusion_model" => "/data/sd-models/diffusion_models/model.gguf"}
         }},
        {:exit, 0}
      ]
    ]

    start_supervised!(
      {Downloader,
       name: name,
       data_dir: tmp,
       hf_home: Path.join(tmp, "hf"),
       hf_bridge: HfBridge.Fake,
       hf_bridge_opts: bridge_opts,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false],
       topic: topic}
    )

    {:ok, ref} =
      Downloader.fetch_preset(name, sample_preset(), token: secret_tok, notify_to: self())

    assert_receive {:fake_hf_bridge, :start_fetch, _, received_opts}, 2000
    assert Keyword.get(received_opts, :token) == secret_tok

    assert_receive {:downloader, :progress, progress}, 2000
    assert progress.percent == 50
    assert_in_delta progress.rate_mbps, 2.0, 0.05

    assert_receive {:downloader, :done, done}, 2000
    assert done.slug == "test-preset"

    assert_receive {:downloader_result, ^ref, {:ok, result}}, 2000
    assert result["slug"] == "test-preset"

    assert_receive {:refreshed, "POST", "/sdcpp/v1/models/refresh"}, 2000

    status = Downloader.status(name)
    refute status.busy
    refute inspect(status) =~ secret_tok
    assert Enum.any?(status.logs, &String.contains?(&1, "[REDACTED]"))
  end

  test "cancels active download cleanly via HfBridge", %{tmp: tmp} do
    test_pid = self()
    topic = "downloader_cancel_#{System.unique_integer([:positive])}"
    Phoenix.PubSub.subscribe(Studio.PubSub, topic)

    name = :"downloader_cancel_#{System.unique_integer([:positive])}"

    bridge_opts = [
      notify_pid: test_pid,
      hold: true,
      fetch_events: [
        {:event,
         %{
           "event" => "progress",
           "slot" => "diffusion_model",
           "repo_id" => "org/model",
           "file" => "model.gguf",
           "bytes" => 100,
           "total" => 1000,
           "rate" => 10.0
         }}
      ]
    ]

    start_supervised!(
      {Downloader,
       name: name,
       data_dir: tmp,
       hf_home: Path.join(tmp, "hf"),
       hf_bridge: HfBridge.Fake,
       hf_bridge_opts: bridge_opts,
       sd_client_opts: [
         base_url: "http://sd.test:8368",
         plug: fn c -> Req.Test.json(c, %{}) end,
         retry: false
       ],
       topic: topic}
    )

    {:ok, ref} = Downloader.fetch_preset(name, sample_preset(), notify_to: self())
    assert_receive {:downloader, :progress, _}, 2000
    assert Downloader.status(name).busy

    assert :ok = Downloader.cancel(name)
    assert_receive {:fake_hf_bridge, :cancel_fetch, _handle}, 2000
    assert_receive {:downloader, :cancelled, "test-preset"}, 2000
    assert_receive {:downloader_result, ^ref, {:error, :cancelled}}, 2000
    refute Downloader.status(name).busy
  end

  test "delegates read-only cache status check through ModelCatalog and HfBridge", %{tmp: tmp} do
    name = :"downloader_status_#{System.unique_integer([:positive])}"

    bridge_opts = [
      check_status: fn _presets ->
        {:ok,
         %{
           "test-preset" => %{
             slug: "test-preset",
             name: "Test Preset",
             cached: true,
             components: [
               %{slot: "diffusion_model", hit: true, bytes: 1234, partial_bytes: 0}
             ]
           }
         }}
      end
    ]

    start_supervised!(
      {Downloader,
       name: name,
       data_dir: tmp,
       hf_home: Path.join(tmp, "hf"),
       hf_bridge: HfBridge.Fake,
       hf_bridge_opts: bridge_opts}
    )

    assert {:ok, status_map} = Downloader.check_status(name, [sample_preset()])
    assert status_map["test-preset"].cached == true

    assert [%{slot: "diffusion_model", hit: true, bytes: 1234}] =
             status_map["test-preset"].components
  end

  test "traps exits, syncs recipes, and supports non-blocking boot sync", %{tmp: tmp} do
    topic = "downloader_sync_#{System.unique_integer([:positive])}"
    Phoenix.PubSub.subscribe(Studio.PubSub, topic)
    test_pid = self()

    plug = fn conn ->
      send(test_pid, {:boot_refreshed, conn.request_path})
      Req.Test.json(conn, %{"ok" => true})
    end

    bridge_opts = [
      sync_recipes: fn presets ->
        assert length(presets) >= 1
        {:ok, %{"synced" => ["my-cached-preset"], "skipped" => ["missing-preset"]}}
      end
    ]

    name = :"downloader_sync_#{System.unique_integer([:positive])}"

    pid =
      start_supervised!(
        {Downloader,
         name: name,
         data_dir: tmp,
         hf_home: Path.join(tmp, "hf"),
         hf_bridge: HfBridge.Fake,
         hf_bridge_opts: bridge_opts,
         sync_recipes_on_boot: true,
         sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false],
         topic: topic}
      )

    assert {:trap_exit, true} = Process.info(pid, :trap_exit)

    assert_receive {:downloader, :recipes_synced,
                    %{"synced" => ["my-cached-preset"], "skipped" => ["missing-preset"]}},
                   2000

    assert_receive {:boot_refreshed, "/sdcpp/v1/models/refresh"}, 2000

    assert {:ok, %{"synced" => ["my-cached-preset"], "skipped" => ["missing-preset"]}} =
             Downloader.sync_recipes(name, [sample_preset()])
  end
end
