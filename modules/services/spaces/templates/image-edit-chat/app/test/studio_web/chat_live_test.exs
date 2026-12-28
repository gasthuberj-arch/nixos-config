defmodule StudioWeb.ChatLiveTest do
  use StudioWeb.ConnCase, async: false

  alias Studio.{Downloader, JobRunner, Presets, ThreadStore}

  @tiny_png Base.decode64!(
              "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
            )

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_chat_live_#{System.unique_integer([:positive])}")
    File.mkdir_p!(Path.join(tmp, "threads"))
    File.mkdir_p!(Path.join(tmp, "uploads"))
    File.mkdir_p!(Path.join(tmp, "outputs"))
    File.mkdir_p!(Path.join(tmp, "sd-models/recipes"))
    File.mkdir_p!(Path.join(tmp, "sd-models/loras"))
    hf_home = Path.join(tmp, "hf")
    File.mkdir_p!(hf_home)

    id = System.unique_integer([:positive])
    store = :"lv_store_#{id}"
    dl = :"lv_dl_#{id}"
    runner = :"lv_runner_#{id}"
    dl_topic = "lv_dl_topic_#{id}"
    sd_topic = "lv_sd_topic_#{id}"
    job_global_topic = JobRunner.global_topic()

    fake_script = Path.join(tmp, "fake_hf_fetch.py")

    File.write!(fake_script, """
    import json, sys, time
    args = sys.argv[1:]
    if "--status" in args:
        idx = args.index("--status")
        presets = json.load(open(args[idx + 1]))
        if isinstance(presets, dict):
            presets = [presets]
        summaries = []
        for p in presets:
            name = p["name"]
            slug = "".join(ch if ch.isalnum() else "-" for ch in name.lower()).strip("-")
            while "--" in slug:
                slug = slug.replace("--", "-")
            repo = p.get("model_repo", "")
            hit = "Ideogram" in repo
            print(json.dumps({
                "event": "cache",
                "preset": slug,
                "slot": "diffusion_model",
                "repo_id": repo,
                "file": p.get("model_file", "model.gguf"),
                "hit": hit,
                "bytes": 5410000000 if hit else 0,
                "partial_bytes": 0 if hit else 123456789
            }))
            summaries.append({"slug": slug, "name": name, "cached": hit})
        print(json.dumps({"event": "done", "presets": summaries}))
    elif "--fetch" in args:
        idx = args.index("--fetch")
        p = json.load(open(args[idx + 1]))
        slug = "".join(ch if ch.isalnum() else "-" for ch in p["name"].lower()).strip("-")
        while "--" in slug:
            slug = slug.replace("--", "-")
        print(json.dumps({"event": "progress", "slot": "diffusion_model", "repo_id": p.get("model_repo", ""), "file": "model.gguf", "bytes": 64, "total": 100, "rate": 12687769.6}), flush=True)
        time.sleep(0.3)
        print(json.dumps({"event": "done", "slug": slug, "recipe_path": "", "files": {}}), flush=True)
    """)

    start_supervised!({ThreadStore, name: store, data_dir: tmp})

    start_supervised!(
      {Downloader,
       name: dl,
       data_dir: tmp,
       hf_home: hf_home,
       python_bin: System.find_executable("python3"),
       script_path: fake_script,
       sd_client_opts: [
         base_url: "http://sd.test:8368",
         plug: fn c -> Req.Test.json(c, %{"ok" => true}) end,
         retry: false
       ],
       topic: dl_topic}
    )

    test_pid = self()
    poll_gate = :ets.new(:poll_gate, [:set, :public])
    :ets.insert(poll_gate, {:mode, :done})

    sd_plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"POST", "/sdcpp/v1/img_gen"} ->
          {:ok, raw, conn} = Plug.Conn.read_body(conn)
          body = Jason.decode!(raw)
          job_id = "job_#{System.unique_integer([:positive])}"
          send(test_pid, {:sd_submitted, job_id, body})
          Req.Test.json(conn, %{"job_id" => job_id, "status" => "queued"})

        {"GET", "/sdcpp/v1/jobs/" <> _job_id} ->
          case :ets.lookup(poll_gate, :mode) do
            [{:mode, :hold}] ->
              Req.Test.json(conn, %{"status" => "sampling", "progress" => 66})

            [{:mode, :error}] ->
              Req.Test.json(conn, %{"status" => "error", "error" => "VRAM OOM"})

            _ ->
              Req.Test.json(conn, %{
                "status" => "done",
                "progress" => 100,
                "images" => [%{"b64_json" => Base.encode64(@tiny_png)}]
              })
          end

        {"POST", "/sdcpp/v1/jobs/" <> _rest} ->
          Req.Test.json(conn, %{"cancelled" => true})

        _ ->
          Req.Test.json(conn, %{"ok" => true})
      end
    end

    start_supervised!(
      {JobRunner,
       name: runner,
       data_dir: tmp,
       thread_store: store,
       downloader: dl,
       downloader_topic: dl_topic,
       sd_server_topic: sd_topic,
       sd_client_opts: [
         base_url: "http://sd.test:8368",
         plug: sd_plug,
         retry: false
       ],
       poll_interval_ms: 25}
    )

    prev_env = %{
      data_dir: Application.get_env(:studio, :data_dir),
      thread_store: Application.get_env(:studio, :thread_store),
      downloader: Application.get_env(:studio, :downloader),
      job_runner: Application.get_env(:studio, :job_runner),
      downloader_topic: Application.get_env(:studio, :downloader_topic)
    }

    Application.put_env(:studio, :data_dir, tmp)
    Application.put_env(:studio, :thread_store, store)
    Application.put_env(:studio, :downloader, dl)
    Application.put_env(:studio, :job_runner, runner)
    Application.put_env(:studio, :downloader_topic, dl_topic)

    on_exit(fn ->
      for {k, v} <- prev_env do
        if is_nil(v), do: Application.delete_env(:studio, k), else: Application.put_env(:studio, k, v)
      end

      File.rm_rf!(tmp)
    end)

    %{
      tmp: tmp,
      store: store,
      dl: dl,
      runner: runner,
      dl_topic: dl_topic,
      job_global_topic: job_global_topic,
      poll_gate: poll_gate
    }
  end

  defp write_recipe!(tmp, preset_name) do
    slug = Presets.slug(preset_name)
    path = Path.join([tmp, "sd-models", "recipes", "#{slug}.json"])
    File.write!(path, Jason.encode!(%{"schema_version" => 1, "name" => preset_name}))
    path
  end

  defp wait_until(fun, attempts \\ 40)
  defp wait_until(_fun, 0), do: flunk("Condition not met within timeout")

  defp wait_until(fun, attempts) do
    if fun.() do
      :ok
    else
      Process.sleep(25)
      wait_until(fun, attempts - 1)
    end
  end

  defp make_exif_rotated_jpeg!(path, width, height) do
    python = System.find_executable("python3")

    script = """
    from PIL import Image
    import sys
    img = Image.new("RGB", (#{width}, #{height}), color=(20, 100, 200))
    exif = Image.Exif()
    exif[274] = 6  # rotate 90 CW
    img.save(sys.argv[1], format="JPEG", exif=exif.tobytes())
    """

    {out, 0} = System.cmd(python, ["-c", script, path], stderr_to_stdout: true)
    _ = out
    File.read!(path)
  end

  describe "thread lifecycle" do
    test "creates, renames inline, and deletes a thread along with unreferenced media", %{
      conn: conn,
      tmp: tmp,
      store: store
    } do
      upload_rel = "uploads/test_up.png"
      output_rel = "outputs/20261227T000000Z-42.png"
      sidecar_rel = "outputs/20261227T000000Z-42.json"
      File.write!(Path.join(tmp, upload_rel), @tiny_png)
      File.write!(Path.join(tmp, output_rel), @tiny_png)
      File.write!(Path.join(tmp, sidecar_rel), ~s({"seed":42}))

      {:ok, thr} = ThreadStore.create_thread(store, "Initial title")

      {:ok, thr} =
        ThreadStore.append_user_message(store, thr["id"], %{
          "prompt" => "hello",
          "input_image" => upload_rel
        })

      user_msg = List.last(thr["messages"])

      {:ok, _asst} =
        ThreadStore.append_assistant_message(store, thr["id"], %{
          "reply_to" => user_msg["id"],
          "status" => "done",
          "output_image" => output_rel,
          "seed" => 42,
          "elapsed_sec" => 1.5
        })

      {:ok, view, html} = live(conn, ~p"/threads/#{thr["id"]}")
      assert html =~ "Initial title"
      assert html =~ ~s(data-busy="false")

      # New Chat button navigates back to /
      view |> element("button[phx-click='new_chat']") |> render_click()
      assert_patch(view, ~p"/")

      # Return to thread via drawer link
      view |> element("a[href='/threads/#{thr["id"]}']") |> render_click()
      assert_patch(view, ~p"/threads/#{thr["id"]}")

      # Inline rename
      view |> element("button[phx-click='start_rename'][phx-value-id='#{thr["id"]}']") |> render_click()

      html =
        view
        |> form("form[phx-submit='rename_thread']", %{"thread_id" => thr["id"], "title" => "Sunset portrait"})
        |> render_submit()

      assert html =~ "Sunset portrait"
      assert {:ok, %{"title" => "Sunset portrait"}} = ThreadStore.get_thread(store, thr["id"])

      # Delete with confirmation removes thread and media + sidecar
      view |> element("button[phx-click='request_delete'][phx-value-id='#{thr["id"]}']") |> render_click()
      view |> element("button[phx-click='confirm_delete'][phx-value-id='#{thr["id"]}']") |> render_click()

      assert_patch(view, ~p"/")
      assert {:error, :not_found} = ThreadStore.get_thread(store, thr["id"])
      refute File.exists?(Path.join(tmp, upload_rel))
      refute File.exists?(Path.join(tmp, output_rel))
      refute File.exists?(Path.join(tmp, sidecar_rel))
    end
  end

  describe "generation, auto-chain, detach, branch, regenerate, retry" do
    test "T2I send, auto-chain, detach chip, Edit this branch, and lightbox", %{
      conn: conn,
      tmp: tmp,
      store: store
    } do
      write_recipe!(tmp, Presets.default_preset_name())
      {:ok, view, _html} = live(conn, ~p"/")

      # Turn 1: T2I from fresh thread
      view
      |> form("#composer-form", %{"prompt" => "a red fox in snow"})
      |> render_submit()

      assert_receive {:sd_submitted, _job1, payload1}, 1000
      assert payload1["prompt"] == "a red fox in snow"
      refute Map.has_key?(payload1, "ref_images")

      assert_patch(view)
      [summary] = ThreadStore.list_threads(store)
      thr_id = summary["id"]

      wait_until(fn -> not ThreadStore.thread_busy?(store, thr_id) end)
      html = render(view)
      assert html =~ "Edit this"
      assert html =~ "Regenerate"
      assert html =~ "Editing"

      {:ok, thr1} = ThreadStore.get_thread(store, thr_id)
      out1 = ThreadStore.latest_output_image(thr1)
      assert is_binary(out1)

      # Open lightbox, verify metadata, download link, zoom toggle
      asst1 = Enum.find(thr1["messages"], &(&1["role"] == "assistant"))
      view |> element("button[phx-click='open_lightbox'][phx-value-msg-id='#{asst1["id"]}']") |> render_click()
      lb_html = render(view)
      assert lb_html =~ "lightbox-modal"
      assert lb_html =~ "a red fox in snow"
      assert lb_html =~ "download"
      assert lb_html =~ to_string(asst1["seed"])
      view |> element("button[phx-click='toggle_lightbox_zoom']") |> render_click()
      assert render(view) =~ "Zoom out"
      view |> element("button[phx-click='close_lightbox']") |> render_click()
      refute render(view) =~ "id=\"lightbox-modal\""

      # Turn 2: auto-chain edits previous output
      view
      |> form("#composer-form", %{"prompt" => "add a blue scarf"})
      |> render_submit()

      assert_receive {:sd_submitted, _job2, payload2}, 1000
      assert is_list(payload2["ref_images"]) and length(payload2["ref_images"]) == 1
      wait_until(fn -> not ThreadStore.thread_busy?(store, thr_id) end)

      html = render(view)
      assert html =~ "editing previous"

      {:ok, thr2} = ThreadStore.get_thread(store, thr_id)
      out2 = ThreadStore.latest_output_image(thr2)
      assert out2 != out1

      # Turn 3: "Edit this" rejects unsafe traversal path
      render_hook(view, "edit_this", %{"image" => "uploads/../threads/secret.json"})
      assert render(view) =~ "Invalid or unavailable reference image"

      # Turn 3: "Edit this" on turn 1 branches from out1
      view |> element("button[phx-click='edit_this'][phx-value-image='#{out1}']") |> render_click()
      assert render(view) =~ "(branched)"

      view
      |> form("#composer-form", %{"prompt" => "make it sunny meadow"})
      |> render_submit()

      assert_receive {:sd_submitted, _job3, payload3}, 1000
      assert is_list(payload3["ref_images"])
      wait_until(fn -> not ThreadStore.thread_busy?(store, thr_id) end)

      {:ok, thr3} = ThreadStore.get_thread(store, thr_id)
      user3 = thr3["messages"] |> Enum.filter(&(&1["role"] == "user")) |> List.last()
      assert user3["parent_image"] == out1
      assert render(view) =~ "branched"

      # Turn 4: detach chip forces pure T2I
      view |> element("button[phx-click='detach_ref']") |> render_click()
      assert render(view) =~ "New image (T2I)"

      view
      |> form("#composer-form", %{"prompt" => "a wooden cabin"})
      |> render_submit()

      assert_receive {:sd_submitted, _job4, payload4}, 1000
      refute Map.has_key?(payload4, "ref_images")
      wait_until(fn -> not ThreadStore.thread_busy?(store, thr_id) end)

      {:ok, thr4} = ThreadStore.get_thread(store, thr_id)
      user4 = thr4["messages"] |> Enum.filter(&(&1["role"] == "user")) |> List.last()
      assert is_nil(user4["parent_image"])
      assert is_nil(user4["input_image"])
    end

    test "regenerate creates a new turn with same prompt and fresh seed", %{
      conn: conn,
      tmp: tmp,
      store: store
    } do
      write_recipe!(tmp, Presets.default_preset_name())
      {:ok, thr} = ThreadStore.create_thread(store)
      {:ok, thr} = ThreadStore.append_user_message(store, thr["id"], %{
        "prompt" => "mountain lake",
        "preset" => Presets.default_preset_name(),
        "params" => %{"width" => 768, "height" => 768, "steps" => 3, "cfg_scale" => 1.0, "guidance" => 0.0, "seed" => 12345}
      })
      user_msg = List.last(thr["messages"])
      {:ok, asst_msg} = ThreadStore.append_assistant_message(store, thr["id"], %{
        "reply_to" => user_msg["id"],
        "status" => "done",
        "output_image" => "outputs/prev.png",
        "seed" => 12345,
        "elapsed_sec" => 2.1
      })

      {:ok, view, _html} = live(conn, ~p"/threads/#{thr["id"]}")
      view |> element("button[phx-click='regenerate'][phx-value-msg-id='#{asst_msg["id"]}']") |> render_click()

      assert_receive {:sd_submitted, _job, payload}, 1000
      assert payload["prompt"] == "mountain lake"
      assert is_integer(payload["seed"]) and payload["seed"] > 0
      wait_until(fn -> not ThreadStore.thread_busy?(store, thr["id"]) end)

      {:ok, updated} = ThreadStore.get_thread(store, thr["id"])
      assert length(updated["messages"]) == 4
    end

    test "retry re-queues an errored turn", %{
      conn: conn,
      tmp: tmp,
      store: store,
      poll_gate: poll_gate
    } do
      write_recipe!(tmp, Presets.default_preset_name())
      :ets.insert(poll_gate, {:mode, :error})

      {:ok, thr} = ThreadStore.create_thread(store)
      {:ok, view, _html} = live(conn, ~p"/threads/#{thr["id"]}")

      view
      |> form("#composer-form", %{"prompt" => "stormy ocean"})
      |> render_submit()

      assert_receive {:sd_submitted, _job1, _payload1}, 1000
      wait_until(fn -> not ThreadStore.thread_busy?(store, thr["id"]) end)

      html = render(view)
      assert html =~ "VRAM OOM"
      assert html =~ "Retry"

      {:ok, thr_err} = ThreadStore.get_thread(store, thr["id"])
      err_msg = Enum.find(thr_err["messages"], &(&1["role"] == "assistant"))

      :ets.insert(poll_gate, {:mode, :done})
      view |> element("button[phx-click='retry'][phx-value-msg-id='#{err_msg["id"]}']") |> render_click()

      assert_receive {:sd_submitted, _job2, payload2}, 1000
      assert payload2["prompt"] == "stormy ocean"
      wait_until(fn -> not ThreadStore.thread_busy?(store, thr["id"]) end)

      {:ok, thr_done} = ThreadStore.get_thread(store, thr["id"])
      last_asst = List.last(thr_done["messages"])
      assert last_asst["status"] == "done"
    end
  end

  describe "guards and concurrency" do
    test "edit-only preset on empty chat shows hint and disables Send", %{conn: conn} do
      {:ok, view, _html} = live(conn, ~p"/")

      view
      |> element("#preset-select")
      |> render_change(%{"preset" => "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)"})

      html = render(view)
      assert html =~ "This preset requires a reference image"
      assert has_element?(view, "#send-button[disabled]")
    end

    test "edit-only preset shows uploading state while upload is in progress, then enables Send", %{
      conn: conn,
      tmp: tmp
    } do
      write_recipe!(tmp, "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)")
      {:ok, view, _html} = live(conn, ~p"/")

      view
      |> element("#preset-select")
      |> render_change(%{"preset" => "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)"})

      upload =
        file_input(view, "#composer-form", :reference_image, [
          %{
            name: "1000008444.png",
            content: @tiny_png,
            type: "image/png"
          }
        ])

      html = render_upload(upload, "1000008444.png", 0)

      assert html =~ "1000008444.png"
      assert html =~ "0%"
      assert html =~ "Uploading image…"
      assert html =~ "Uploading…"
      refute html =~ "New image (T2I)"
      refute html =~ "This preset requires a reference image"
      assert has_element?(view, "#send-button[disabled]")

      render_upload(upload, "1000008444.png", 100)
      assert has_element?(view, "#ref-chip")
      refute has_element?(view, "#send-button[disabled]")

      view
      |> form("#composer-form", %{"prompt" => "create a pretty computer with gnu"})
      |> render_submit()

      assert_receive {:sd_submitted, _job, payload}, 1000
      assert is_list(payload["ref_images"]) and length(payload["ref_images"]) == 1
    end

    test "busy thread locks Send and sets data-busy, while other thread can queue", %{
      conn: conn,
      tmp: tmp,
      store: store,
      poll_gate: poll_gate
    } do
      write_recipe!(tmp, Presets.default_preset_name())
      :ets.insert(poll_gate, {:mode, :hold})

      {:ok, thr_a} = ThreadStore.create_thread(store, "Thread A")
      {:ok, thr_b} = ThreadStore.create_thread(store, "Thread B")

      {:ok, view, html} = live(conn, ~p"/threads/#{thr_a["id"]}")
      assert html =~ ~s(data-busy="false")

      view |> form("#composer-form", %{"prompt" => "slow job A"}) |> render_submit()
      assert_receive {:sd_submitted, _job_a, _}, 1000

      html_busy = render(view)
      assert html_busy =~ ~s(data-busy="true")
      assert has_element?(view, "#send-button[disabled]")

      # Switch to Thread B -> Send is enabled and can queue
      view |> element("a[href='/threads/#{thr_b["id"]}']") |> render_click()
      assert_patch(view, ~p"/threads/#{thr_b["id"]}")
      refute has_element?(view, "#send-button[disabled]")
      assert render(view) =~ ~s(data-busy="true")

      view |> form("#composer-form", %{"prompt" => "queued job B"}) |> render_submit()
      assert ThreadStore.thread_busy?(store, thr_b["id"])

      # Deleting a busy thread cancels its job before removing the thread
      view |> element("button[phx-click='request_delete'][phx-value-id='#{thr_b["id"]}']") |> render_click()
      view |> element("button[phx-click='confirm_delete'][phx-value-id='#{thr_b["id"]}']") |> render_click()
      assert_patch(view, ~p"/")
      assert {:error, :not_found} = ThreadStore.get_thread(store, thr_b["id"])

      # Cancel Thread A to settle cleanly
      view |> element("a[href='/threads/#{thr_a["id"]}']") |> render_click()
      view |> element("button[phx-click='cancel_job']") |> render_click()

      wait_until(fn ->
        not ThreadStore.thread_busy?(store, thr_a["id"])
      end)

      assert render(view) =~ ~s(data-busy="false")
    end
  end

  describe "PubSub progress and reconnect replay" do
    test "renders live progress stages and replays finished job on fresh mount", %{
      conn: conn,
      store: store
    } do
      {:ok, thr} = ThreadStore.create_thread(store)
      {:ok, thr} = ThreadStore.append_user_message(store, thr["id"], %{
        "prompt" => "cyberpunk alley",
        "preset" => Presets.default_preset_name(),
        "params" => %{"width" => 768, "height" => 768, "steps" => 3, "cfg_scale" => 1.0, "guidance" => 0.0, "seed" => -1}
      })
      user_msg = List.last(thr["messages"])
      {:ok, asst_msg} = ThreadStore.append_assistant_message(store, thr["id"], %{
        "reply_to" => user_msg["id"],
        "status" => "downloading",
        "stage" => "downloading",
        "progress" => 0
      })

      {:ok, view, _html} = live(conn, ~p"/threads/#{thr["id"]}")
      topic = JobRunner.topic(thr["id"])

      Phoenix.PubSub.broadcast(Studio.PubSub, topic, {:job_progress, thr["id"], asst_msg["id"], %{stage: "downloading", progress: 64, rate_mbps: 12.1}})
      assert render(view) =~ "downloading 64% (12.1 MB/s)"

      Phoenix.PubSub.broadcast(Studio.PubSub, topic, {:job_progress, thr["id"], asst_msg["id"], %{stage: "queued", progress: 0}})
      assert render(view) =~ "queued"

      Phoenix.PubSub.broadcast(Studio.PubSub, topic, {:job_progress, thr["id"], asst_msg["id"], %{stage: "loading", progress: 0}})
      assert render(view) =~ "loading model"

      Phoenix.PubSub.broadcast(Studio.PubSub, topic, {:job_progress, thr["id"], asst_msg["id"], %{stage: "sampling", progress: 66}})
      assert render(view) =~ "step 2/3"

      Phoenix.PubSub.broadcast(Studio.PubSub, topic, {:job_progress, thr["id"], asst_msg["id"], %{stage: "decoding", progress: 95}})
      assert render(view) =~ "decoding"

      # Simulate job completing while disconnected, then fresh mount replays it
      {:ok, _} = ThreadStore.update_message(store, thr["id"], asst_msg["id"], %{
        "status" => "done",
        "stage" => "done",
        "progress" => 100,
        "output_image" => "outputs/replayed.png",
        "seed" => 999,
        "elapsed_sec" => 4.2
      })

      {:ok, _view2, html2} = live(conn, ~p"/threads/#{thr["id"]}")
      assert html2 =~ "/media/outputs/replayed.png"
      assert html2 =~ "seed 999"
      assert html2 =~ "4.2s"
    end
  end

  describe "presets, settings, and Models & Downloads sheet" do
    test "preset switching updates defaults, persists last preset, and T2I auto-detaches", %{
      conn: conn,
      tmp: tmp,
      store: store
    } do
      {:ok, thr} = ThreadStore.create_thread(store)
      {:ok, thr} = ThreadStore.append_user_message(store, thr["id"], %{"prompt" => "seed"})
      user_msg = List.last(thr["messages"])
      {:ok, _} = ThreadStore.append_assistant_message(store, thr["id"], %{
        "reply_to" => user_msg["id"],
        "status" => "done",
        "output_image" => "outputs/a.png"
      })

      {:ok, view, _html} = live(conn, ~p"/threads/#{thr["id"]}")
      assert render(view) =~ "Editing"

      # Open settings popover
      view |> element("button[phx-click='toggle_settings']") |> render_click()
      assert render(view) =~ "Auto (match input aspect)"
      assert render(view) =~ "832x1216"

      # Switch to FLUX.1-Kontext-dev -> updates steps=20, guidance=2.5, persists
      view
      |> element("#preset-select")
      |> render_change(%{"preset" => "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)"})

      settings_html = render(view)
      assert settings_html =~ ~s(value="20")
      assert settings_html =~ ~s(value="2.5")
      assert Presets.last_preset(data_dir: tmp) == "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)"

      # Enter HF token and verify it is NOT echoed into rendered HTML or written to disk
      token_val = ["hf", "demo", "mem", "only", "12345"] |> Enum.join("_")
      view
      |> form("#settings-popover form", %{"resolution" => "512x512", "hf_token" => token_val})
      |> render_change()

      refute render(view) =~ token_val
      assert render(view) =~ "Clear token"
      refute File.exists?(Path.join(tmp, "hf_token"))

      # Switch to T2I-only preset -> auto-detaches reference chip
      view
      |> element("#preset-select")
      |> render_change(%{"preset" => "Chroma Unlocked (Q4_K_M, Uncensored T2I)"})

      assert render(view) =~ "New image (T2I)"
      refute render(view) =~ ~s(id="ref-chip")
    end

    test "Models & Downloads sheet shows cache status, pre-downloads, cancels, has no delete, and saves custom preset", %{
      conn: conn,
      tmp: tmp,
      dl: dl
    } do
      {:ok, view, _html} = live(conn, ~p"/")
      view |> element("#thread-drawer button[phx-click='open_models']") |> render_click()

      wait_until(fn ->
        html = render(view)
        html =~ "5.41 GB" or html =~ "Cached"
      end)

      html = render(view)
      assert html =~ "Models &amp; Downloads"
      assert html =~ "5.41 GB"
      assert html =~ "partial (123.5 MB)"
      refute html =~ "Delete Cache"
      refute html =~ "phx-click=\"delete_model\""

      # Pre-download triggers Downloader and toggles data-busy
      view
      |> element("button[phx-click='pre_download'][phx-value-preset='Chroma Unlocked (Q4_K_M, Uncensored T2I)']")
      |> render_click()

      assert Downloader.busy?(dl)
      assert render(view) =~ ~s(data-busy="true")

      view |> element("#active-cancel-download") |> render_click()
      refute Downloader.busy?(dl)

      # Custom preset form writes /data/presets.json including encoder/lora/sampler/extra args
      view
      |> form("#custom-preset-form", %{
        "name" => "My Custom Lab Preset",
        "mode" => "both",
        "model_repo" => "example/custom-gguf",
        "model_file" => "custom-Q4_K_M.gguf",
        "clip_l_repo" => "example/clip",
        "clip_l_file" => "clip_l.safetensors",
        "t5xxl_repo" => "example/t5",
        "t5xxl_file" => "t5.gguf",
        "lora_scale" => "0.8",
        "sampler" => "euler_a",
        "extra_model_args" => "foo=bar",
        "steps" => "15",
        "cfg_scale" => "3.0",
        "guidance" => "1.5"
      })
      |> render_submit()

      assert render(view) =~ "My Custom Lab Preset"
      assert File.regular?(Path.join(tmp, "presets.json"))
      saved = Presets.get("My Custom Lab Preset", data_dir: tmp)
      assert saved["steps"] == 15
      assert saved["clip_l_repo"] == "example/clip"
      assert saved["clip_l_file"] == "clip_l.safetensors"
      assert saved["t5xxl_repo"] == "example/t5"
      assert saved["t5xxl_file"] == "t5.gguf"
      assert saved["lora_scale"] == 0.8
      assert saved["sampler"] == "euler_a"
      assert saved["extra_model_args"] == "foo=bar"
    end

    test "refreshes model_statuses when downloader broadcasts :done", %{
      conn: conn,
      dl_topic: dl_topic
    } do
      {:ok, view, _html} = live(conn, ~p"/")
      Phoenix.PubSub.broadcast(Studio.PubSub, dl_topic, {:downloader, :done, %{slug: "ideogram"}})

      wait_until(fn ->
        render(view)
        :sys.get_state(view.pid).socket.assigns.model_statuses != %{}
      end)

      statuses = :sys.get_state(view.pid).socket.assigns.model_statuses
      assert is_map(statuses)
      assert Map.has_key?(statuses, Presets.slug(Presets.default_preset_name()))
    end
  end

  describe "auto resolution for chained/branched edits" do
    test "uses output sidecar dimensions and falls back to image_prep clamped dimensions", %{
      conn: conn,
      tmp: tmp,
      store: store
    } do
      write_recipe!(tmp, Presets.default_preset_name())

      # Case 1: output with sidecar 832x1216
      out_sidecar = "outputs/with_sidecar.png"
      File.write!(Path.join(tmp, out_sidecar), @tiny_png)
      File.write!(Path.join(tmp, "outputs/with_sidecar.json"), Jason.encode!(%{"width" => 832, "height" => 1216}))

      {:ok, thr1} = ThreadStore.create_thread(store)
      {:ok, thr1} = ThreadStore.append_user_message(store, thr1["id"], %{"prompt" => "seed"})
      u1 = List.last(thr1["messages"])
      {:ok, _} = ThreadStore.append_assistant_message(store, thr1["id"], %{
        "reply_to" => u1["id"],
        "status" => "done",
        "output_image" => out_sidecar
      })

      {:ok, view1, _html} = live(conn, ~p"/threads/#{thr1["id"]}")
      view1 |> form("#composer-form", %{"prompt" => "chain sidecar"}) |> render_submit()
      assert_receive {:sd_submitted, _job1, payload1}, 1000
      assert payload1["width"] == 832
      assert payload1["height"] == 1216

      # Case 2: output without sidecar (2048x1024 -> clamped to 1024x512)
      out_no_sidecar = "outputs/no_sidecar.png"
      python = System.find_executable("python3")
      {_, 0} = System.cmd(python, [
        "-c",
        "from PIL import Image; import sys; Image.new('RGB', (2048, 1024)).save(sys.argv[1], 'PNG')",
        Path.join(tmp, out_no_sidecar)
      ])

      {:ok, thr2} = ThreadStore.create_thread(store)
      {:ok, thr2} = ThreadStore.append_user_message(store, thr2["id"], %{"prompt" => "seed"})
      u2 = List.last(thr2["messages"])
      {:ok, _} = ThreadStore.append_assistant_message(store, thr2["id"], %{
        "reply_to" => u2["id"],
        "status" => "done",
        "output_image" => out_no_sidecar
      })

      {:ok, view2, _html} = live(conn, ~p"/threads/#{thr2["id"]}")
      view2 |> form("#composer-form", %{"prompt" => "chain fallback"}) |> render_submit()
      assert_receive {:sd_submitted, _job2, payload2}, 1000
      assert payload2["width"] == 1024
      assert payload2["height"] == 512
    end
  end

  describe "uploads" do
    test "uploads EXIF-rotated JPEG via image_prep.py, keeps file input mounted, and rejects non-images", %{
      conn: conn,
      tmp: tmp
    } do
      write_recipe!(tmp, Presets.default_preset_name())
      src_jpg = Path.join(tmp, "rotated.jpg")
      content = make_exif_rotated_jpeg!(src_jpg, 800, 400)

      {:ok, view, html} = live(conn, ~p"/")
      assert html =~ ~s(type="file")

      # Valid image upload runs real scripts/image_prep.py (800x400 rotated -> 400x800)
      upload =
        file_input(view, "#composer-form", :reference_image, [
          %{
            name: "rotated.jpg",
            content: content,
            type: "image/jpeg"
          }
        ])

      render_upload(upload, "rotated.jpg")
      assert has_element?(view, "#ref-chip")
      assert has_element?(view, "input[type='file']")

      view |> form("#composer-form", %{"prompt" => "make it dramatic"}) |> render_submit()
      assert_receive {:sd_submitted, _job, payload}, 1000
      assert payload["width"] == 400
      assert payload["height"] == 800
      assert is_list(payload["ref_images"])

      # Reject non-image extension
      bad_upload =
        file_input(view, "#composer-form", :reference_image, [
          %{
            name: "notes.txt",
            content: "not an image",
            type: "text/plain"
          }
        ])

      assert {:error, _} = render_upload(bad_upload, "notes.txt")
      assert render(view) =~ "Unsupported file type"

      # Reject corrupt bytes disguised as PNG via image_prep.py
      fake_png =
        file_input(view, "#composer-form", :reference_image, [
          %{
            name: "corrupt.png",
            content: "definitely not png bytes",
            type: "image/png"
          }
        ])

      render_upload(fake_png, "corrupt.png")
      assert render(view) =~ "Unsupported or invalid image"
    end
  end

  describe "download progress formatting" do
    test "formats component index, speed, and ETA in progress_label and format_eta" do
      msg = %{"id" => "asst_1", "stage" => "downloading", "status" => "downloading", "progress" => 0}

      live_prog = %{
        "asst_1" => %{
          stage: "downloading",
          progress: 64,
          rate_mbps: 12.1,
          eta_sec: 135,
          file_index: 2,
          file_count: 4
        }
      }

      assert StudioWeb.ChatLive.progress_label(msg, [], live_prog) ==
               "downloading 2/4 64% (12.1 MB/s, ETA 2m 15s)"

      assert StudioWeb.ChatLive.format_eta(45) == "45s"
      assert StudioWeb.ChatLive.format_eta(135) == "2m 15s"
      assert StudioWeb.ChatLive.format_eta(3900) == "1h 05m"
      assert StudioWeb.ChatLive.format_eta(nil) == nil
    end
  end
end
