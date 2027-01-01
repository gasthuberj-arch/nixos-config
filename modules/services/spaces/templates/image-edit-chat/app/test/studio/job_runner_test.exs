defmodule Studio.JobRunnerTest do
  use ExUnit.Case, async: true

  alias Studio.{Downloader, HfBridge, JobRunner, ModelCatalog, ThreadStore}

  # 1x1 valid PNG bytes
  @tiny_png Base.decode64!(
              "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
            )

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_jobs_#{System.unique_integer([:positive])}")
    File.mkdir_p!(Path.join(tmp, "threads"))
    File.mkdir_p!(Path.join(tmp, "uploads"))
    File.mkdir_p!(Path.join(tmp, "outputs"))
    File.mkdir_p!(Path.join(tmp, "sd-models/recipes"))
    File.mkdir_p!(Path.join(tmp, "sd-models/loras"))

    store_name = :"store_#{System.unique_integer([:positive])}"
    dl_name = :"dl_#{System.unique_integer([:positive])}"
    dl_topic = "dl_topic_#{System.unique_integer([:positive])}"
    sd_topic = "sd_topic_#{System.unique_integer([:positive])}"

    start_supervised!({ThreadStore, name: store_name, data_dir: tmp})

    on_exit(fn -> File.rm_rf!(tmp) end)

    %{
      tmp: tmp,
      store: store_name,
      dl: dl_name,
      dl_topic: dl_topic,
      sd_topic: sd_topic
    }
  end

  defp write_recipe!(tmp, preset_name) do
    path = ModelCatalog.recipe_path(Path.join(tmp, "sd-models"), preset_name)
    File.mkdir_p!(Path.dirname(path))
    File.write!(path, Jason.encode!(%{"schema_version" => 1, "name" => preset_name}))
    path
  end

  defp start_fake_downloader(dl_name, dl_topic, tmp, bridge_opts \\ []) do
    start_supervised!(
      {Downloader,
       name: dl_name,
       data_dir: tmp,
       hf_home: Path.join(tmp, "hf"),
       sd_model_dir: Path.join(tmp, "sd-models"),
       hf_bridge: HfBridge.Fake,
       hf_bridge_opts: bridge_opts,
       sd_client_opts: [
         base_url: "http://sd.test:8368",
         plug: fn c -> Req.Test.json(c, %{"ok" => true}) end,
         retry: false
       ],
       topic: dl_topic}
    )
  end

  test "rejects edit-only preset when no reference image is available", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    start_fake_downloader(dl, dl_topic, tmp)
    runner = :"runner_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: fn c -> Req.Test.json(c, %{}) end, retry: false]}
    )

    {:ok, thread} = ThreadStore.create_thread(store)

    assert {:error, :reference_image_required} =
             JobRunner.enqueue(runner, thread["id"], %{
               "prompt" => "make it blue",
               "preset" => "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)"
             })
  end

  test "runs full T2I job, saves PNG + sidecar JSON with lora fields, and broadcasts updates", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = ModelCatalog.default_preset_name()
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    test_pid = self()
    poll_count = :atomics.new(1, [])

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          {:ok, raw, conn} = Plug.Conn.read_body(conn)
          send(test_pid, {:submitted, Jason.decode!(raw)})
          Req.Test.json(conn, %{"job_id" => "sdjob_42", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_42"} ->
          n = :atomics.add_get(poll_count, 1, 1)

          if n == 1 do
            Req.Test.json(conn, %{"id" => "sdjob_42", "status" => "sampling", "progress" => 50})
          else
            Req.Test.json(conn, %{
              "id" => "sdjob_42",
              "status" => "done",
              "progress" => 100,
              "images" => [Base.encode64(@tiny_png)]
            })
          end
      end
    end

    runner = :"runner_t2i_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 20,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thread} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thread["id"]))

    assert {:ok, %{assistant_message: asst}} =
             JobRunner.enqueue(runner, thread["id"], %{
               "prompt" => "a calm lake at dusk",
               "negative_prompt" => "blurry",
               "preset" => preset_name,
               "params" => %{"width" => 512, "height" => 512, "steps" => 3, "cfg_scale" => 1.0, "guidance" => 0.0, "seed" => 123}
             })

    assert_receive {:submitted, body}, 1000
    assert body["lora"] == [
             %{
               "path" => "ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors",
               "multiplier" => 1.0
             }
           ]
    refute Map.has_key?(body, "ref_images")
    assert body["seed"] == 123

    assert_receive {:job_update, _, %{"status" => "done"} = done_msg}, 2000
    assert done_msg["id"] == asst["id"]
    assert done_msg["seed"] == 123
    assert is_binary(done_msg["output_image"])
    assert String.starts_with?(done_msg["output_image"], "outputs/")

    png_path = Path.join(tmp, done_msg["output_image"])
    json_path = Path.rootname(png_path) <> ".json"
    assert File.read!(png_path) == @tiny_png

    meta = json_path |> File.read!() |> Jason.decode!()
    assert meta["task"] == "t2i"
    assert meta["preset"] == preset_name
    assert meta["prompt"] == "a calm lake at dusk"
    assert meta["negative_prompt"] == "blurry"
    assert meta["width"] == 512
    assert meta["height"] == 512
    assert meta["steps"] == 3
    assert meta["seed"] == 123
    assert meta["lora_repo"] == "lvladikov/Ideogram-4.6-dev-Distill-3steps-eDMD-LADD-LoRA"
    assert meta["lora_file"] == "ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors"
    assert meta["lora_scale"] == 1.0

    # Regenerate submits same prompt with a new random seed
    assert {:ok, %{user_message: regen_u, assistant_message: regen_a}} =
             JobRunner.regenerate(runner, thread["id"], done_msg["id"])

    assert regen_u["prompt"] == "a calm lake at dusk"
    assert regen_a["id"] != done_msg["id"]
    assert_receive {:submitted, regen_body}, 1000
    assert regen_body["seed"] != 123
    assert regen_body["seed"] > 0
  end

  test "auto-downloads missing recipe before submitting to sd-server", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    slug = ModelCatalog.slug(preset_name)
    recipe_path = ModelCatalog.recipe_path(Path.join(tmp, "sd-models"), slug)

    start_fake_downloader(dl, dl_topic, tmp,
      on_fetch: fn _preset, _handle, emit, _opts ->
        emit.(
          {:event,
           %{
             "event" => "progress",
             "slot" => "diffusion_model",
             "repo_id" => "city96/FLUX.1-schnell-gguf",
             "file" => "model.gguf",
             "bytes" => 50,
             "total" => 100,
             "rate" => 1_048_576.0
           }}
        )

        File.write!(recipe_path, Jason.encode!(%{"schema_version" => 1, "name" => preset_name}))

        emit.(
          {:event,
           %{
             "event" => "done",
             "slug" => slug,
             "recipe_path" => recipe_path,
             "files" => %{}
           }}
        )

        emit.({:exit, 0})
      end
    )

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          Req.Test.json(conn, %{"job_id" => "sdjob_dl", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_dl"} ->
          Req.Test.json(conn, %{"id" => "sdjob_dl", "status" => "done", "images" => [Base.encode64(@tiny_png)]})
      end
    end

    runner = :"runner_dl_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 20,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thread} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thread["id"]))

    assert {:ok, _} =
             JobRunner.enqueue(runner, thread["id"], %{
               "prompt" => "neon city",
               "preset" => preset_name
             })

    assert_receive {:job_update, _, %{"status" => "downloading"}}, 1500
    assert_receive {:job_update, _, %{"status" => "done"}}, 3000
  end

  test "enforces FIFO across threads, max 1 job per thread, and fails only active job on sd-server crash", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    test_pid = self()
    job_seq = :atomics.new(1, [])

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          n = :atomics.add_get(job_seq, 1, 1)
          send(test_pid, {:job_started, n})
          Req.Test.json(conn, %{"job_id" => "sdjob_#{n}", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_1"} ->
          Req.Test.json(conn, %{"id" => "sdjob_1", "status" => "sampling", "progress" => 30})

        {"GET", "/sdcpp/v1/jobs/sdjob_2"} ->
          Req.Test.json(conn, %{"id" => "sdjob_2", "status" => "done", "images" => [Base.encode64(@tiny_png)]})
      end
    end

    runner = :"runner_fifo_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 30,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, t1} = ThreadStore.create_thread(store)
    {:ok, t2} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(t1["id"]))
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(t2["id"]))

    assert {:ok, _} = JobRunner.enqueue(runner, t1["id"], %{"prompt" => "one", "preset" => preset_name})
    # Same thread rejected while active
    assert {:error, :thread_busy} =
             JobRunner.enqueue(runner, t1["id"], %{"prompt" => "dup", "preset" => preset_name})

    # Second thread queues cleanly
    assert {:ok, _} = JobRunner.enqueue(runner, t2["id"], %{"prompt" => "two", "preset" => preset_name})
    assert_receive {:job_started, 1}, 1000

    # Crash sd-server -> only t1's job errors, t2 runs next and finishes
    Phoenix.PubSub.broadcast(Studio.PubSub, sd_topic, {:sd_server, :crashed, 139})

    assert_receive {:job_update, t1_id, %{"status" => "error", "error" => err}}, 1500
    assert t1_id == t1["id"]
    assert err =~ "sd-server crashed"

    assert_receive {:job_started, 2}, 1500
    assert_receive {:job_update, t2_id, %{"status" => "done"}}, 1500
    assert t2_id == t2["id"]
  end

  test "cancels active job and calls sd-server cancel endpoint", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    test_pid = self()

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          Req.Test.json(conn, %{"job_id" => "sdjob_c", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_c"} ->
          Req.Test.json(conn, %{"id" => "sdjob_c", "status" => "sampling", "progress" => 25})

        {"POST", "/sdcpp/v1/jobs/sdjob_c/cancel"} ->
          send(test_pid, :cancelled_upstream)
          Req.Test.json(conn, %{"id" => "sdjob_c", "status" => "cancelled"})
      end
    end

    runner = :"runner_cancel_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 40,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thread} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thread["id"]))

    assert {:ok, _} = JobRunner.enqueue(runner, thread["id"], %{"prompt" => "slow", "preset" => preset_name})
    assert_receive {:job_update, _, %{"status" => "sampling"}}, 1500

    assert :ok = JobRunner.cancel(runner, thread["id"])
    assert_receive :cancelled_upstream, 1000
    assert_receive {:job_update, _, %{"status" => "cancelled"}}, 1000
    refute JobRunner.busy?(runner)
  end

  test "retries a failed turn with identical prompt, preset, and seed", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    test_pid = self()
    attempt = :atomics.new(1, [])

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          {:ok, raw, conn} = Plug.Conn.read_body(conn)
          n = :atomics.add_get(attempt, 1, 1)
          send(test_pid, {:attempt, n, Jason.decode!(raw)})
          Req.Test.json(conn, %{"job_id" => "sdjob_r#{n}", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_r1"} ->
          Req.Test.json(conn, %{"id" => "sdjob_r1", "status" => "error", "error" => "boom"})

        {"GET", "/sdcpp/v1/jobs/sdjob_r2"} ->
          Req.Test.json(conn, %{"id" => "sdjob_r2", "status" => "done", "images" => [Base.encode64(@tiny_png)]})
      end
    end

    runner = :"runner_retry_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 20,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thread} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thread["id"]))

    assert {:ok, %{user_message: u1, assistant_message: failed_msg}} =
             JobRunner.enqueue(runner, thread["id"], %{
               "prompt" => "retry me",
               "preset" => preset_name,
               "params" => %{"seed" => 777}
             })

    assert u1["ref_source"] == "none"

    assert_receive {:attempt, 1, body1}, 1000
    assert_receive {:job_update, _, %{"status" => "error", "error" => "boom"}}, 1500

    assert {:ok, _} = JobRunner.retry(runner, thread["id"], failed_msg["id"])
    assert_receive {:attempt, 2, body2}, 1000
    assert body2["prompt"] == body1["prompt"]
    assert body2["seed"] == 777
    assert_receive {:job_update, _, %{"status" => "done"}}, 1500
  end

  test "ignores unsafe ref_image paths in sd payload", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = ModelCatalog.default_preset_name()
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    secret = Path.join(tmp, "threads/secret.txt")
    File.write!(secret, "must-not-leak")

    test_pid = self()

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          {:ok, raw, conn} = Plug.Conn.read_body(conn)
          send(test_pid, {:submitted, Jason.decode!(raw)})
          Req.Test.json(conn, %{"job_id" => "sdjob_safe_ref", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_safe_ref"} ->
          Req.Test.json(conn, %{"id" => "sdjob_safe_ref", "status" => "done", "images" => [Base.encode64(@tiny_png)]})
      end
    end

    runner = :"runner_safe_ref_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 20,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thread} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thread["id"]))

    assert {:ok, %{user_message: safe_u}} =
             JobRunner.enqueue(runner, thread["id"], %{
               "prompt" => "try traversal",
               "preset" => preset_name,
               "input_image" => "uploads/../threads/secret.txt"
             })

    assert safe_u["ref_source"] == "upload"

    assert_receive {:submitted, body}, 1000
    refute Map.has_key?(body, "ref_images")
    refute Map.has_key?(body, "model_args")
    assert_receive {:job_update, _, %{"status" => "done"}}, 1500
  end

  test "confines output_path to data_dir/outputs and explicit :allowed_output_dirs", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    outside = Path.join(System.tmp_dir!(), "studio_jr_outside_#{System.unique_integer([:positive])}.png")
    File.write!(outside, @tiny_png)

    extra_dir = Path.join(tmp, "extra_outputs")
    File.mkdir_p!(extra_dir)
    extra_png = Path.join(extra_dir, "extra.png")
    File.write!(extra_png, @tiny_png)

    outputs_png = Path.join([tmp, "outputs", "raw_from_sd.png"])
    File.write!(outputs_png, @tiny_png)

    escape_link = Path.join([tmp, "outputs", "escape_link.png"])
    File.ln_s!(outside, escape_link)

    on_exit(fn -> File.rm(outside) end)

    paths = :ets.new(:out_paths, [:set, :public])

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          Req.Test.json(conn, %{"job_id" => "sdjob_path", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_path"} ->
          [{:path, p}] = :ets.lookup(paths, :path)
          Req.Test.json(conn, %{"id" => "sdjob_path", "status" => "done", "output_path" => p})
      end
    end

    runner = :"runner_outpath_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       allowed_output_dirs: [extra_dir],
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 20,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thr} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thr["id"]))

    # Outside path rejected
    :ets.insert(paths, {:path, outside})
    assert {:ok, _} = JobRunner.enqueue(runner, thr["id"], %{"prompt" => "bad1", "preset" => preset_name})
    assert_receive {:job_update, _, %{"status" => "error", "error" => err1}}, 1500
    assert err1 =~ "forbidden"

    # Symlink escape rejected
    :ets.insert(paths, {:path, escape_link})
    assert {:ok, _} = JobRunner.enqueue(runner, thr["id"], %{"prompt" => "bad2", "preset" => preset_name})
    assert_receive {:job_update, _, %{"status" => "error", "error" => err2}}, 1500
    assert err2 =~ "forbidden"

    # data_dir/outputs accepted
    :ets.insert(paths, {:path, outputs_png})
    assert {:ok, _} = JobRunner.enqueue(runner, thr["id"], %{"prompt" => "ok1", "preset" => preset_name})
    assert_receive {:job_update, _, %{"status" => "done", "output_image" => rel1}}, 1500
    assert File.read!(Path.join(tmp, rel1)) == @tiny_png

    # explicit :allowed_output_dirs accepted
    :ets.insert(paths, {:path, extra_png})
    assert {:ok, _} = JobRunner.enqueue(runner, thr["id"], %{"prompt" => "ok2", "preset" => preset_name})
    assert_receive {:job_update, _, %{"status" => "done", "output_image" => rel2}}, 1500
    assert File.read!(Path.join(tmp, rel2)) == @tiny_png
  end

  test "appends numeric suffix on same-second same-seed output collision", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          Req.Test.json(conn, %{"job_id" => "sdjob_col", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_col"} ->
          Req.Test.json(conn, %{"id" => "sdjob_col", "status" => "done", "images" => [Base.encode64(@tiny_png)]})
      end
    end

    runner = :"runner_col_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 15,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thr} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thr["id"]))

    # Pre-create collision file for current second and next second so test is deterministic
    now = DateTime.utc_now()
    for offset <- 0..2 do
      stamp = now |> DateTime.add(offset, :second) |> Calendar.strftime("%Y%m%dT%H%M%SZ")
      File.write!(Path.join([tmp, "outputs", "#{stamp}-555.png"]), "existing")
      File.write!(Path.join([tmp, "outputs", "#{stamp}-555.json"]), ~s({"keep":true}))
    end

    assert {:ok, _} =
             JobRunner.enqueue(runner, thr["id"], %{
               "prompt" => "same seed",
               "preset" => preset_name,
               "params" => %{"seed" => 555}
             })

    assert_receive {:job_update, _, %{"status" => "done", "output_image" => rel}}, 1500
    assert rel =~ ~r/^outputs\/\d{8}T\d{6}Z-555-2\.png$/
    assert File.read!(Path.join(tmp, rel)) == @tiny_png

    # Existing files untouched
    for offset <- 0..2 do
      stamp = now |> DateTime.add(offset, :second) |> Calendar.strftime("%Y%m%dT%H%M%SZ")
      assert File.read!(Path.join([tmp, "outputs", "#{stamp}-555.png"])) == "existing"
    end
  end

  test "skips saving orphaned output when thread is deleted before completion", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    gate = :atomics.new(1, [])

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          Req.Test.json(conn, %{"job_id" => "sdjob_del", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_del"} ->
          if :atomics.get(gate, 1) == 0 do
            Req.Test.json(conn, %{"id" => "sdjob_del", "status" => "sampling", "progress" => 10})
          else
            Req.Test.json(conn, %{"id" => "sdjob_del", "status" => "done", "images" => [Base.encode64(@tiny_png)]})
          end
      end
    end

    runner = :"runner_del_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 25,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thr} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thr["id"]))

    assert {:ok, _} = JobRunner.enqueue(runner, thr["id"], %{"prompt" => "vanish", "preset" => preset_name})
    assert_receive {:job_update, _, %{"status" => "sampling"}}, 1500

    :ok = ThreadStore.delete_thread(store, thr["id"])
    :atomics.put(gate, 1, 1)

    Process.sleep(100)
    refute JobRunner.busy?(runner)
    assert File.ls!(Path.join(tmp, "outputs")) == []
  end

  test "parses real sd-server structured progress and nested result completion", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    poll_count = :atomics.new(1, [])

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          Req.Test.json(conn, %{"job_id" => "sdjob_real", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_real"} ->
          n = :atomics.add_get(poll_count, 1, 1)

          if n == 1 do
            Req.Test.json(conn, %{
              "id" => "sdjob_real",
              "status" => "generating",
              "progress" => %{
                "stage" => "sampling",
                "completed" => 2,
                "total" => 3,
                "unit" => "steps"
              }
            })
          else
            Req.Test.json(conn, %{
              "id" => "sdjob_real",
              "status" => "completed",
              "result" => %{
                "output_format" => "png",
                "images" => [
                  %{"index" => 0, "b64_json" => Base.encode64(@tiny_png)}
                ]
              }
            })
          end
      end
    end

    runner = :"runner_real_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 20,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thread} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thread["id"]))

    assert {:ok, %{assistant_message: asst}} =
             JobRunner.enqueue(runner, thread["id"], %{
               "prompt" => "real sd-server shape",
               "preset" => preset_name
             })

    assert_receive {:job_update, _, %{"status" => "sampling", "stage" => "sampling", "progress" => 67}},
                   1500

    assert_receive {:job_progress, _, asst_id,
                    %{stage: "sampling", progress: 67, step: 2, total_steps: 3}},
                   1500

    assert asst_id == asst["id"]

    assert_receive {:job_update, _, %{"status" => "done", "output_image" => rel}}, 1500
    assert File.read!(Path.join(tmp, rel)) == @tiny_png
  end

  test "formats structured error map from failed sd-server job safely", %{
    tmp: tmp,
    store: store,
    dl: dl,
    dl_topic: dl_topic,
    sd_topic: sd_topic
  } do
    preset_name = "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
    write_recipe!(tmp, preset_name)
    start_fake_downloader(dl, dl_topic, tmp)

    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          Req.Test.json(conn, %{"job_id" => "sdjob_fail", "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/sdjob_fail"} ->
          Req.Test.json(conn, %{
            "id" => "sdjob_fail",
            "status" => "failed",
            "error" => %{"code" => "out_of_memory", "message" => "VRAM OOM"}
          })
      end
    end

    runner = :"runner_fail_#{System.unique_integer([:positive])}"

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       sd_model_dir: Path.join(tmp, "sd-models"),
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       poll_interval_ms: 20,
       sd_client_opts: [base_url: "http://sd.test:8368", plug: plug, retry: false]}
    )

    {:ok, thread} = ThreadStore.create_thread(store)
    Phoenix.PubSub.subscribe(Studio.PubSub, JobRunner.topic(thread["id"]))

    assert {:ok, _} =
             JobRunner.enqueue(runner, thread["id"], %{
               "prompt" => "oom prompt",
               "preset" => preset_name
             })

    assert_receive {:job_update, _,
                    %{"status" => "error", "error" => "VRAM OOM (out_of_memory)"}},
                   1500

    refute JobRunner.busy?(runner)
  end
end
