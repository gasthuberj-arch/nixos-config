defmodule StudioWeb.ChatLive do
  @moduledoc """
  Gemini-style mobile-first LiveView chat interface for image generation and editing.

  Coordinates `Studio.ThreadStore`, `Studio.Presets`, `Studio.JobRunner`, and
  `Studio.Downloader` over `Phoenix.PubSub`.
  """

  use StudioWeb, :live_view

  alias Studio.{Downloader, JobRunner, MediaPath, Presets, ThreadStore}

  @resolution_options [
    {"Auto (match input aspect)", "auto"},
    {"512×512", "512x512"},
    {"768×768", "768x768"},
    {"1024×1024", "1024x1024"},
    {"832×1216 (portrait)", "832x1216"},
    {"1216×832 (landscape)", "1216x832"}
  ]

  @default_hidden_timeout_ms 5 * 60 * 1000
  @default_idle_timeout_ms 10 * 60 * 1000

  @default_custom_form %{
    "name" => "",
    "mode" => "both",
    "model_repo" => "",
    "model_file" => "",
    "vae_repo" => "",
    "vae_file" => "",
    "llm_repo" => "",
    "llm_file" => "",
    "clip_l_repo" => "",
    "clip_l_file" => "",
    "t5xxl_repo" => "",
    "t5xxl_file" => "",
    "lora_repo" => "",
    "lora_file" => "",
    "lora_scale" => "1.0",
    "steps" => "20",
    "cfg_scale" => "1.0",
    "guidance" => "0.0",
    "sampler" => "euler",
    "extra_model_args" => ""
  }

  @impl true
  def mount(_params, _session, socket) do
    cfg = runtime_config()
    presets = Presets.list(data_dir: cfg.data_dir)
    selected_name = Presets.last_preset(data_dir: cfg.data_dir)
    selected_preset = find_preset(presets, selected_name)
    defaults = Presets.default_params(selected_preset || %{})

    if connected?(socket) do
      Phoenix.PubSub.subscribe(cfg.pubsub, cfg.job_global_topic)
      Phoenix.PubSub.subscribe(cfg.pubsub, cfg.downloader_topic)
    end

    dl_state = safe_dl_status(cfg.downloader)
    threads = safe_list_threads(cfg.thread_store)

    socket =
      socket
      |> assign(
        cfg: cfg,
        page_title: "Image Edit Chat",
        threads: threads,
        thread_id: nil,
        thread: nil,
        thread_not_found: nil,
        messages: [],
        subscribed_thread_topic: nil,
        drawer_open: false,
        renaming_id: nil,
        rename_value: "",
        confirm_delete_id: nil,
        presets: presets,
        selected_preset_name: (selected_preset && selected_preset["name"]) || selected_name,
        selected_preset: selected_preset,
        resolution_options: @resolution_options,
        resolution: "auto",
        steps: defaults["steps"],
        cfg_scale: defaults["cfg_scale"],
        guidance: defaults["guidance"],
        sampler: defaults["sampler"],
        seed: -1,
        negative_prompt: "",
        hf_token: "",
        hf_token_set: false,
        settings_open: false,
        prompt: "",
        attached_upload: nil,
        upload_error: nil,
        branch_image: nil,
        detach: false,
        live_progress: %{},
        thread_busy: false,
        app_busy: compute_app_busy(cfg, false, dl_state),
        hidden_timeout_ms: cfg.hidden_timeout_ms,
        idle_timeout_ms: cfg.idle_timeout_ms,
        lightbox_msg_id: nil,
        lightbox_zoomed: false,
        models_open: false,
        model_statuses: %{},
        model_status_loading: false,
        model_status_error: nil,
        dl_state: dl_state,
        custom_preset_form: @default_custom_form,
        custom_preset_error: nil,
        custom_preset_success: nil,
        composer_error: nil
      )
      |> allow_upload(:reference_image,
        accept: ~w(.png .jpg .jpeg .webp),
        max_entries: 1,
        max_file_size: 20_000_000,
        auto_upload: true,
        progress: &handle_upload_progress/3
      )

    {:ok, socket}
  end

  @impl true
  def handle_params(%{"id" => id}, _uri, socket) do
    {:noreply, load_thread(socket, id)}
  end

  def handle_params(_params, _uri, socket) do
    socket =
      socket
      |> swap_thread_subscription(nil)
      |> assign(
        thread_id: nil,
        thread: nil,
        thread_not_found: nil,
        messages: [],
        thread_busy: false,
        live_progress: %{},
        lightbox_msg_id: nil,
        lightbox_zoomed: false,
        composer_error: nil,
        drawer_open: false
      )
      |> refresh_busy()
      |> refresh_threads()

    {:noreply, socket}
  end

  # Drawer & thread events

  @impl true
  def handle_event("toggle_drawer", _params, socket) do
    {:noreply, update(socket, :drawer_open, &(!&1))}
  end

  def handle_event("close_drawer", _params, socket) do
    {:noreply, assign(socket, drawer_open: false)}
  end

  def handle_event("new_chat", _params, socket) do
    socket =
      socket
      |> assign(
        prompt: "",
        attached_upload: nil,
        upload_error: nil,
        branch_image: nil,
        detach: false,
        composer_error: nil,
        drawer_open: false,
        renaming_id: nil,
        confirm_delete_id: nil
      )
      |> push_patch(to: ~p"/")

    {:noreply, socket}
  end

  def handle_event("start_rename", %{"id" => id}, socket) do
    title =
      socket.assigns.threads
      |> Enum.find_value("", fn t -> if t["id"] == id, do: t["title"] end)

    {:noreply, assign(socket, renaming_id: id, rename_value: title, confirm_delete_id: nil)}
  end

  def handle_event("cancel_rename", _params, socket) do
    {:noreply, assign(socket, renaming_id: nil, rename_value: "")}
  end

  def handle_event("rename_thread", %{"thread_id" => id, "title" => title}, socket) do
    case ThreadStore.rename_thread(socket.assigns.cfg.thread_store, id, title) do
      {:ok, updated} ->
        socket =
          socket
          |> assign(renaming_id: nil, rename_value: "")
          |> then(fn s ->
            if s.assigns.thread_id == id, do: assign(s, thread: updated), else: s
          end)
          |> refresh_threads()

        {:noreply, socket}

      {:error, _reason} ->
        {:noreply, assign(socket, renaming_id: nil, rename_value: "")}
    end
  end

  def handle_event("request_delete", %{"id" => id}, socket) do
    {:noreply, assign(socket, confirm_delete_id: id, renaming_id: nil)}
  end

  def handle_event("cancel_delete", _params, socket) do
    {:noreply, assign(socket, confirm_delete_id: nil)}
  end

  def handle_event("confirm_delete", %{"id" => id}, socket) do
    _ = JobRunner.cancel(socket.assigns.cfg.job_runner, id)
    _ = ThreadStore.delete_thread(socket.assigns.cfg.thread_store, id)

    socket =
      socket
      |> assign(confirm_delete_id: nil)
      |> refresh_threads()
      |> refresh_busy()

    if socket.assigns.thread_id == id do
      {:noreply, push_patch(socket, to: ~p"/")}
    else
      {:noreply, socket}
    end
  end

  # Composer & settings events

  def handle_event("validate_composer", params, socket) do
    {:noreply, assign(socket, prompt: Map.get(params, "prompt", socket.assigns.prompt))}
  end

  def handle_event("cancel_upload", %{"ref" => ref}, socket) do
    {:noreply,
     socket
     |> cancel_upload(:reference_image, ref)
     |> assign(upload_error: nil)}
  end

  def handle_event("detach_ref", _params, socket) do
    {:noreply,
     assign(socket,
       attached_upload: nil,
       branch_image: nil,
       detach: true,
       upload_error: nil,
       composer_error: nil
     )}
  end

  def handle_event("select_preset", %{"preset" => name}, socket) do
    apply_preset(socket, name)
  end

  def handle_event("toggle_settings", _params, socket) do
    {:noreply, update(socket, :settings_open, &(!&1))}
  end

  def handle_event("close_settings", _params, socket) do
    {:noreply, assign(socket, settings_open: false)}
  end

  def handle_event("update_settings", params, socket) do
    resolution = Map.get(params, "resolution", socket.assigns.resolution)
    steps = parse_int(params["steps"], socket.assigns.steps, 1, 200)
    cfg_scale = parse_float(params["cfg_scale"], socket.assigns.cfg_scale, 0.0, 30.0)
    guidance = parse_float(params["guidance"], socket.assigns.guidance, 0.0, 30.0)
    seed = parse_seed(params["seed"], socket.assigns.seed)
    negative_prompt = Map.get(params, "negative_prompt", socket.assigns.negative_prompt)

    {hf_token, hf_token_set} =
      case Map.get(params, "hf_token") do
        nil ->
          {socket.assigns.hf_token, socket.assigns.hf_token_set}

        "" ->
          {socket.assigns.hf_token, socket.assigns.hf_token_set}

        raw ->
          trimmed = String.trim(raw)
          if trimmed == "", do: {socket.assigns.hf_token, socket.assigns.hf_token_set}, else: {trimmed, true}
      end

    {:noreply,
     assign(socket,
       resolution: resolution,
       steps: steps,
       cfg_scale: cfg_scale,
       guidance: guidance,
       seed: seed,
       negative_prompt: negative_prompt,
       hf_token: hf_token,
       hf_token_set: hf_token_set
     )}
  end

  def handle_event("clear_hf_token", _params, socket) do
    {:noreply, assign(socket, hf_token: "", hf_token_set: false)}
  end

  def handle_event("send_prompt", params, socket) do
    prompt = params |> Map.get("prompt", socket.assigns.prompt) |> to_string() |> String.trim()
    socket = assign(socket, prompt: prompt, composer_error: nil)

    cond do
      prompt == "" ->
        {:noreply, assign(socket, composer_error: "Enter a prompt to send.")}

      socket.assigns.thread_busy ->
        {:noreply, assign(socket, composer_error: "This thread already has an active job.")}

      pending_upload?(socket.assigns) ->
        {:noreply,
         assign(socket,
           composer_error: "Wait for the reference image upload to finish."
         )}

      edit_only_without_ref?(socket.assigns) ->
        {:noreply,
         assign(socket,
           composer_error: "This preset requires a reference image. Attach a photo or switch preset."
         )}

      true ->
        do_send_prompt(socket, prompt)
    end
  end

  # Message action events

  def handle_event("cancel_job", params, socket) do
    tid = Map.get(params, "thread-id") || socket.assigns.thread_id

    if is_binary(tid) do
      _ = JobRunner.cancel(socket.assigns.cfg.job_runner, tid)
    end

    {:noreply, socket |> reload_active_thread() |> refresh_busy()}
  end

  def handle_event("edit_this", %{"image" => image}, socket) do
    case MediaPath.resolve_safe(socket.assigns.cfg.data_dir, image) do
      {:ok, _abs_path} ->
        {:noreply,
         assign(socket,
           branch_image: image,
           attached_upload: nil,
           detach: false,
           upload_error: nil,
           composer_error: nil,
           lightbox_msg_id: nil,
           lightbox_zoomed: false
         )}

      {:error, _reason} ->
        {:noreply,
         assign(socket,
           composer_error: "Invalid or unavailable reference image.",
           lightbox_msg_id: nil,
           lightbox_zoomed: false
         )}
    end
  end

  def handle_event("regenerate", %{"msg-id" => msg_id}, socket) do
    if tid = socket.assigns.thread_id do
      opts = maybe_hf_token_opt(socket.assigns.hf_token)

      case JobRunner.regenerate(socket.assigns.cfg.job_runner, tid, msg_id, opts) do
        {:ok, _reply} ->
          {:noreply,
           socket
           |> assign(lightbox_msg_id: nil, lightbox_zoomed: false, composer_error: nil)
           |> reload_active_thread()
           |> refresh_threads()
           |> refresh_busy()}

        {:error, reason} ->
          {:noreply, assign(socket, composer_error: format_job_error(reason))}
      end
    else
      {:noreply, socket}
    end
  end

  def handle_event("retry", %{"msg-id" => msg_id}, socket) do
    if tid = socket.assigns.thread_id do
      opts = maybe_hf_token_opt(socket.assigns.hf_token)

      case JobRunner.retry(socket.assigns.cfg.job_runner, tid, msg_id, opts) do
        {:ok, _reply} ->
          {:noreply,
           socket
           |> assign(composer_error: nil)
           |> reload_active_thread()
           |> refresh_threads()
           |> refresh_busy()}

        {:error, reason} ->
          {:noreply, assign(socket, composer_error: format_job_error(reason))}
      end
    else
      {:noreply, socket}
    end
  end

  # Lightbox events

  def handle_event("open_lightbox", %{"msg-id" => msg_id}, socket) do
    {:noreply, assign(socket, lightbox_msg_id: msg_id, lightbox_zoomed: false)}
  end

  def handle_event("close_lightbox", _params, socket) do
    {:noreply, assign(socket, lightbox_msg_id: nil, lightbox_zoomed: false)}
  end

  def handle_event("toggle_lightbox_zoom", _params, socket) do
    {:noreply, update(socket, :lightbox_zoomed, &(!&1))}
  end

  # Models & Downloads sheet events

  def handle_event("open_models", _params, socket) do
    socket =
      socket
      |> assign(
        models_open: true,
        drawer_open: false,
        dl_state: safe_dl_status(socket.assigns.cfg.downloader),
        custom_preset_error: nil,
        custom_preset_success: nil
      )
      |> refresh_model_statuses()

    {:noreply, socket}
  end

  def handle_event("close_models", _params, socket) do
    {:noreply, assign(socket, models_open: false)}
  end

  def handle_event("refresh_model_statuses", _params, socket) do
    {:noreply, refresh_model_statuses(socket)}
  end

  def handle_event("pre_download", %{"preset" => name}, socket) do
    case Presets.get(name, data_dir: socket.assigns.cfg.data_dir) do
      nil ->
        {:noreply, assign(socket, model_status_error: "Unknown preset.")}

      preset ->
        opts = maybe_token_opt(socket.assigns.hf_token)

        case Downloader.fetch_preset(socket.assigns.cfg.downloader, preset, opts) do
          {:ok, _ref} ->
            {:noreply,
             socket
             |> assign(dl_state: safe_dl_status(socket.assigns.cfg.downloader), model_status_error: nil)
             |> refresh_busy()}

          {:error, :busy} ->
            {:noreply, assign(socket, model_status_error: "Another download is already running.")}
        end
    end
  end

  def handle_event("cancel_download", _params, socket) do
    _ = Downloader.cancel(socket.assigns.cfg.downloader)

    {:noreply,
     socket
     |> assign(dl_state: safe_dl_status(socket.assigns.cfg.downloader))
     |> refresh_busy()}
  end

  def handle_event("save_custom_preset", params, socket) do
    cfg = socket.assigns.cfg

    case Presets.save_custom(params, data_dir: cfg.data_dir) do
      {:ok, preset} ->
        presets = Presets.list(data_dir: cfg.data_dir)

        socket =
          socket
          |> assign(
            presets: presets,
            custom_preset_form: @default_custom_form,
            custom_preset_error: nil,
            custom_preset_success: "Saved preset \"#{preset["name"]}\"."
          )
          |> refresh_model_statuses()

        {:noreply, socket}

      {:error, reason} ->
        {:noreply,
         assign(socket,
           custom_preset_form: Map.merge(@default_custom_form, stringify_keys(params)),
           custom_preset_error: reason,
           custom_preset_success: nil
         )}
    end
  end

  # PubSub events

  @impl true
  def handle_info({:job_update, thread_id, msg}, socket) do
    socket =
      if socket.assigns.thread_id == thread_id do
        socket = reload_active_thread(socket)

        live_progress =
          if msg["status"] in ThreadStore.in_flight_statuses() do
            socket.assigns.live_progress
          else
            Map.delete(socket.assigns.live_progress, msg["id"])
          end

        assign(socket, live_progress: live_progress)
      else
        socket
      end

    {:noreply, socket |> refresh_threads() |> refresh_busy()}
  end

  def handle_info({:job_progress, thread_id, msg_id, progress_map}, socket) do
    socket =
      if socket.assigns.thread_id == thread_id do
        live = Map.put(socket.assigns.live_progress, msg_id, progress_map)
        assign(socket, live_progress: live)
      else
        socket
      end

    {:noreply, refresh_busy(socket)}
  end

  def handle_info({:downloader, :done, _payload}, socket) do
    dl_state = safe_dl_status(socket.assigns.cfg.downloader)

    socket =
      socket
      |> assign(dl_state: dl_state)
      |> refresh_busy()
      |> refresh_model_statuses()

    {:noreply, socket}
  end

  def handle_info({:downloader, _event, _payload}, socket) do
    dl_state = safe_dl_status(socket.assigns.cfg.downloader)

    socket =
      socket
      |> assign(dl_state: dl_state)
      |> refresh_busy()

    {:noreply, socket}
  end

  def handle_info({:model_statuses_loaded, result}, socket) do
    case result do
      {:ok, statuses} ->
        {:noreply, assign(socket, model_statuses: statuses, model_status_loading: false, model_status_error: nil)}

      {:error, reason} ->
        {:noreply,
         assign(socket,
           model_status_loading: false,
           model_status_error: "Cache check unavailable: #{inspect_reason(reason)}"
         )}
    end
  end

  def handle_info(_msg, socket), do: {:noreply, socket}

  # Upload handling

  defp handle_upload_progress(:reference_image, entry, socket) do
    if entry.done? do
      result =
        consume_uploaded_entry(socket, entry, fn %{path: tmp_path} ->
          {:ok, run_image_prep(tmp_path, socket.assigns.cfg)}
        end)

      case result do
        {:ok, meta} ->
          {:noreply,
           assign(socket,
             attached_upload: meta,
             branch_image: nil,
             detach: false,
             upload_error: nil,
             composer_error: nil
           )}

        {:error, reason} ->
          {:noreply, assign(socket, attached_upload: nil, upload_error: reason)}
      end
    else
      {:noreply, socket}
    end
  end

  defp run_image_prep(src_path, cfg) do
    uploads_dir = Path.join(cfg.data_dir, "uploads")
    File.mkdir_p!(uploads_dir)
    stamp = DateTime.utc_now() |> Calendar.strftime("%Y%m%dT%H%M%SZ")
    rand = Base.encode16(:crypto.strong_rand_bytes(4), case: :lower)
    filename = "upload_#{stamp}_#{rand}.png"
    dst_path = Path.join(uploads_dir, filename)

    case System.cmd(cfg.python_bin, [cfg.image_prep_script, src_path, dst_path],
           stderr_to_stdout: true
         ) do
      {output, 0} ->
        case Jason.decode(String.trim(output)) do
          {:ok, %{"width" => w, "height" => h, "suggested_width" => sw, "suggested_height" => sh}} ->
            {:ok,
             %{
               path: "uploads/#{filename}",
               width: w,
               height: h,
               suggested_width: sw,
               suggested_height: sh
             }}

          _ ->
            File.rm(dst_path)
            {:error, "Invalid response from image_prep.py"}
        end

      {output, _code} ->
        File.rm(dst_path)
        {:error, "Unsupported or invalid image: #{String.trim(output)}"}
    end
  rescue
    err ->
      {:error, "Image processing failed: #{Exception.message(err)}"}
  end

  # Core actions

  defp do_send_prompt(socket, prompt) do
    cfg = socket.assigns.cfg

    {socket, thread_id, created?} =
      case socket.assigns.thread_id do
        nil ->
          {:ok, thr} = ThreadStore.create_thread(cfg.thread_store)
          {swap_thread_subscription(socket, thr["id"]), thr["id"], true}

        id ->
          {socket, id, false}
      end

    {width, height} = resolve_dimensions(socket.assigns)

    params = %{
      "width" => width,
      "height" => height,
      "steps" => socket.assigns.steps,
      "cfg_scale" => socket.assigns.cfg_scale,
      "guidance" => socket.assigns.guidance,
      "sampler" => socket.assigns.sampler,
      "seed" => socket.assigns.seed
    }

    attrs =
      %{
        "prompt" => prompt,
        "negative_prompt" => socket.assigns.negative_prompt,
        "preset" => socket.assigns.selected_preset_name,
        "params" => params,
        "hf_token" => blank_to_nil(socket.assigns.hf_token)
      }
      |> put_ref_attrs(socket.assigns)

    case JobRunner.enqueue(cfg.job_runner, thread_id, attrs) do
      {:ok, %{thread: thread}} ->
        socket =
          socket
          |> assign(
            thread_id: thread_id,
            thread: thread,
            thread_not_found: nil,
            messages: thread["messages"] || [],
            prompt: "",
            attached_upload: nil,
            branch_image: nil,
            detach: false,
            upload_error: nil,
            composer_error: nil,
            thread_busy: true
          )
          |> refresh_threads()
          |> refresh_busy()

        if created? do
          {:noreply, push_patch(socket, to: ~p"/threads/#{thread_id}")}
        else
          {:noreply, socket}
        end

      {:error, reason} ->
        {:noreply, assign(socket, composer_error: format_job_error(reason))}
    end
  end

  defp put_ref_attrs(attrs, assigns) do
    preset_mode = preset_mode(assigns.selected_preset)

    cond do
      preset_mode == "t2i" ->
        Map.put(attrs, "detach", true)

      assigns.attached_upload ->
        Map.put(attrs, "input_image", assigns.attached_upload.path)

      is_binary(assigns.branch_image) ->
        Map.put(attrs, "branch_image", assigns.branch_image)

      assigns.detach ->
        Map.put(attrs, "detach", true)

      true ->
        attrs
    end
  end

  defp apply_preset(socket, name) do
    cfg = socket.assigns.cfg

    case Presets.get(name, data_dir: cfg.data_dir) do
      nil ->
        {:noreply, socket}

      preset ->
        _ = Presets.put_last_preset(name, data_dir: cfg.data_dir)
        defaults = Presets.default_params(preset)
        is_t2i = preset["mode"] == "t2i"

        socket =
          assign(socket,
            selected_preset_name: name,
            selected_preset: preset,
            steps: defaults["steps"],
            cfg_scale: defaults["cfg_scale"],
            guidance: defaults["guidance"],
            sampler: defaults["sampler"],
            composer_error: nil,
            detach: if(is_t2i, do: true, else: socket.assigns.detach),
            branch_image: if(is_t2i, do: nil, else: socket.assigns.branch_image),
            attached_upload: if(is_t2i, do: nil, else: socket.assigns.attached_upload)
          )

        {:noreply, socket}
    end
  end

  defp load_thread(socket, id) do
    cfg = socket.assigns.cfg

    case ThreadStore.get_thread(cfg.thread_store, id) do
      {:ok, thread} ->
        messages = thread["messages"] || []
        busy = thread_messages_busy?(messages)

        socket
        |> swap_thread_subscription(id)
        |> assign(
          thread_id: id,
          thread: thread,
          thread_not_found: nil,
          messages: messages,
          thread_busy: busy,
          live_progress: %{},
          branch_image: nil,
          attached_upload: nil,
          detach: false,
          upload_error: nil,
          composer_error: nil,
          lightbox_msg_id: nil,
          lightbox_zoomed: false,
          drawer_open: false
        )
        |> refresh_threads()
        |> refresh_busy()

      {:error, _} ->
        socket
        |> swap_thread_subscription(nil)
        |> assign(
          thread_id: nil,
          thread: nil,
          thread_not_found: id,
          messages: [],
          thread_busy: false,
          live_progress: %{},
          drawer_open: false
        )
        |> refresh_threads()
        |> refresh_busy()
    end
  end

  defp reload_active_thread(%{assigns: %{thread_id: nil}} = socket), do: socket

  defp reload_active_thread(%{assigns: %{thread_id: id, cfg: cfg}} = socket) do
    case ThreadStore.get_thread(cfg.thread_store, id) do
      {:ok, thread} ->
        messages = thread["messages"] || []
        assign(socket, thread: thread, messages: messages, thread_busy: thread_messages_busy?(messages))

      _ ->
        socket
    end
  end

  defp swap_thread_subscription(socket, new_thread_id) do
    cfg = socket.assigns.cfg
    old_topic = socket.assigns.subscribed_thread_topic
    new_topic = if is_binary(new_thread_id), do: JobRunner.topic(new_thread_id), else: nil

    if connected?(socket) do
      if old_topic && old_topic != new_topic do
        Phoenix.PubSub.unsubscribe(cfg.pubsub, old_topic)
      end

      if new_topic && new_topic != old_topic do
        Phoenix.PubSub.subscribe(cfg.pubsub, new_topic)
      end
    end

    assign(socket, subscribed_thread_topic: new_topic)
  end

  defp refresh_threads(socket) do
    assign(socket, threads: safe_list_threads(socket.assigns.cfg.thread_store))
  end

  defp refresh_busy(socket) do
    dl_state = safe_dl_status(socket.assigns.cfg.downloader)
    app_busy = compute_app_busy(socket.assigns.cfg, socket.assigns.thread_busy, dl_state)
    assign(socket, dl_state: dl_state, app_busy: app_busy)
  end

  defp refresh_model_statuses(socket) do
    cfg = socket.assigns.cfg
    presets = socket.assigns.presets
    token = blank_to_nil(socket.assigns.hf_token)
    parent = self()

    Task.start(fn ->
      opts = if token, do: [token: token], else: []
      result = safe_check_status(cfg.downloader, presets, opts)
      send(parent, {:model_statuses_loaded, result})
    end)

    assign(socket, model_status_loading: true, model_status_error: nil)
  end

  defp compute_app_busy(cfg, thread_busy, dl_state) do
    thread_busy or safe_job_busy?(cfg.job_runner) or (dl_state && dl_state.busy) == true
  end

  defp resolve_dimensions(assigns) do
    case assigns.resolution do
      "auto" ->
        cond do
          assigns.attached_upload ->
            {assigns.attached_upload.suggested_width, assigns.attached_upload.suggested_height}

          true ->
            case effective_ref(assigns) do
              {source, rel} when source in [:chain, :branch] and is_binary(rel) ->
                resolve_ref_dimensions(assigns.cfg, rel)

              _ ->
                {768, 768}
            end
        end

      spec when is_binary(spec) ->
        case String.split(spec, "x") do
          [w, h] ->
            case {Integer.parse(w), Integer.parse(h)} do
              {{wi, ""}, {hi, ""}} -> {wi, hi}
              _ -> {768, 768}
            end

          _ ->
            {768, 768}
        end

      _ ->
        {768, 768}
    end
  end

  defp resolve_ref_dimensions(cfg, rel) do
    case MediaPath.resolve_safe(cfg.data_dir, rel) do
      {:ok, abs_path} ->
        case read_sidecar_dimensions(rel, abs_path) do
          {:ok, dims} -> dims
          :error -> probe_image_dimensions(cfg, abs_path)
        end

      {:error, _} ->
        {768, 768}
    end
  end

  defp read_sidecar_dimensions("outputs/" <> _, abs_path) do
    sidecar = Path.rootname(abs_path) <> ".json"

    with {:ok, raw} <- File.read(sidecar),
         {:ok, %{"width" => w, "height" => h}} <- Jason.decode(raw),
         true <- is_integer(w) and w > 0 and is_integer(h) and h > 0 do
      {:ok, {w, h}}
    else
      _ -> :error
    end
  end

  defp read_sidecar_dimensions(_rel, _abs_path), do: :error

  defp probe_image_dimensions(cfg, abs_path) do
    py = """
    import json, os, sys
    from PIL import Image, ImageOps
    script_dir = os.path.dirname(os.path.abspath(sys.argv[1]))
    sys.path.insert(0, script_dir)
    import image_prep
    with Image.open(sys.argv[2]) as img:
        w, h = ImageOps.exif_transpose(img).size
    sw, sh = image_prep.suggest_dimensions(w, h, max_side=1024, min_side=256, multiple=16)
    print(json.dumps({"width": sw, "height": sh}))
    """

    case System.cmd(cfg.python_bin, ["-c", py, cfg.image_prep_script, abs_path],
           stderr_to_stdout: true
         ) do
      {output, 0} ->
        case Jason.decode(String.trim(output)) do
          {:ok, %{"width" => w, "height" => h}}
          when is_integer(w) and is_integer(h) and w > 0 and h > 0 ->
            {w, h}

          _ ->
            {768, 768}
        end

      _ ->
        {768, 768}
    end
  rescue
    _ -> {768, 768}
  end

  # View helpers

  def effective_ref(assigns) do
    mode = preset_mode(assigns.selected_preset)

    cond do
      mode == "t2i" ->
        {:none, nil}

      assigns.attached_upload ->
        {:upload, assigns.attached_upload.path}

      is_binary(assigns.branch_image) ->
        {:branch, assigns.branch_image}

      assigns.detach ->
        {:none, nil}

      assigns.thread && ThreadStore.latest_output_image(assigns.thread) ->
        {:chain, ThreadStore.latest_output_image(assigns.thread)}

      true ->
        {:none, nil}
    end
  end

  def pending_upload?(assigns) do
    case get_in(assigns, [:uploads, :reference_image]) do
      %{entries: entries} when is_list(entries) ->
        Enum.any?(entries, fn entry -> entry.valid? and not entry.done? end)

      _ ->
        false
    end
  end

  def edit_only_without_ref?(assigns) do
    preset_mode(assigns.selected_preset) == "edit" and
      elem(effective_ref(assigns), 1) == nil and
      not pending_upload?(assigns)
  end

  def send_disabled?(assigns) do
    assigns.thread_busy or pending_upload?(assigns) or edit_only_without_ref?(assigns)
  end

  def preset_mode(nil), do: "both"
  def preset_mode(preset), do: preset["mode"] || "both"

  def media_url(nil), do: nil
  def media_url(rel) when is_binary(rel), do: "/media/" <> String.trim_leading(rel, "/")

  def ref_badge_label(messages, user_msg) do
    cond do
      is_binary(user_msg["input_image"]) ->
        "attached"

      is_binary(user_msg["parent_image"]) ->
        idx = Enum.find_index(messages, &(&1["id"] == user_msg["id"])) || 0

        prev_output =
          messages
          |> Enum.take(idx)
          |> Enum.reverse()
          |> Enum.find_value(fn
            %{"role" => "assistant", "status" => "done", "output_image" => img}
            when is_binary(img) and img != "" ->
              img

            _ ->
              nil
          end)

        if prev_output && prev_output == user_msg["parent_image"] do
          "editing previous"
        else
          "branched"
        end

      true ->
        nil
    end
  end

  def progress_label(msg, messages, live_progress) do
    live = Map.get(live_progress, msg["id"], %{})
    stage = Map.get(live, :stage) || Map.get(live, "stage") || msg["stage"] || msg["status"] || "queued"
    progress = Map.get(live, :progress) || Map.get(live, "progress") || msg["progress"] || 0
    rate_mbps = Map.get(live, :rate_mbps) || Map.get(live, "rate_mbps")
    eta_sec = Map.get(live, :eta_sec) || Map.get(live, "eta_sec")
    file_index = Map.get(live, :file_index) || Map.get(live, "file_index")
    file_count = Map.get(live, :file_count) || Map.get(live, "file_count")
    step = Map.get(live, :step) || Map.get(live, "step")
    total_steps = Map.get(live, :total_steps) || Map.get(live, "total_steps")

    case to_string(stage) do
      "downloading" ->
        base =
          if is_integer(file_index) and is_integer(file_count) and file_count > 0 do
            "downloading #{file_index}/#{file_count} #{progress}%"
          else
            "downloading #{progress}%"
          end

        details =
          []
          |> then(fn acc ->
            if is_number(rate_mbps) and rate_mbps > 0 do
              acc ++ ["#{:erlang.float_to_binary(rate_mbps / 1, decimals: 1)} MB/s"]
            else
              acc
            end
          end)
          |> then(fn acc ->
            case format_eta(eta_sec) do
              nil -> acc
              eta -> acc ++ ["ETA #{eta}"]
            end
          end)

        if details == [] do
          base
        else
          "#{base} (#{Enum.join(details, ", ")})"
        end

      "queued" ->
        "queued"

      "loading" ->
        "loading model"

      "sampling" ->
        cond do
          is_integer(step) and is_integer(total_steps) and total_steps > 0 ->
            "step #{step}/#{total_steps}"

          true ->
            user_steps = linked_user_steps(messages, msg)

            if is_integer(user_steps) and user_steps > 0 and progress > 0 do
              cur = max(1, min(user_steps, round(progress * user_steps / 100)))
              "step #{cur}/#{user_steps}"
            else
              "sampling #{progress}%"
            end
        end

      "decoding" ->
        "decoding"

      other ->
        other
    end
  end

  def progress_percent(msg, live_progress) do
    live = Map.get(live_progress, msg["id"], %{})
    pct = Map.get(live, :progress) || Map.get(live, "progress") || msg["progress"] || 0
    pct |> max(0) |> min(100)
  end

  def linked_user_msg(messages, asst_msg) do
    reply_to = asst_msg["reply_to"]
    Enum.find(messages, fn m -> m["id"] == reply_to end)
  end

  defp linked_user_steps(messages, asst_msg) do
    case linked_user_msg(messages, asst_msg) do
      %{"params" => %{"steps" => s}} when is_integer(s) -> s
      _ -> nil
    end
  end

  def in_flight?(msg) do
    msg["status"] in ThreadStore.in_flight_statuses()
  end

  def format_eta(seconds) when is_number(seconds) and seconds >= 0 do
    secs = round(seconds)

    cond do
      secs < 60 ->
        "#{secs}s"

      secs < 3600 ->
        mins = div(secs, 60)
        rem_secs = rem(secs, 60)
        "#{mins}m #{String.pad_leading(Integer.to_string(rem_secs), 2, "0")}s"

      true ->
        hours = div(secs, 3600)
        mins = div(rem(secs, 3600), 60)
        "#{hours}h #{String.pad_leading(Integer.to_string(mins), 2, "0")}m"
    end
  end

  def format_eta(_), do: nil

  def format_bytes(bytes) when is_integer(bytes) and bytes >= 1_000_000_000 do
    "#{:erlang.float_to_binary(bytes / 1_000_000_000, decimals: 2)} GB"
  end

  def format_bytes(bytes) when is_integer(bytes) and bytes >= 1_000_000 do
    "#{:erlang.float_to_binary(bytes / 1_000_000, decimals: 1)} MB"
  end

  def format_bytes(bytes) when is_integer(bytes) and bytes > 0 do
    "#{max(1, div(bytes, 1024))} KB"
  end

  def format_bytes(_), do: "0 B"

  def relative_time(nil), do: ""

  def relative_time(iso) when is_binary(iso) do
    case DateTime.from_iso8601(iso) do
      {:ok, dt, _offset} ->
        diff = max(0, DateTime.diff(DateTime.utc_now(), dt, :second))

        cond do
          diff < 60 -> "just now"
          diff < 3600 -> "#{div(diff, 60)}m ago"
          diff < 86_400 -> "#{div(diff, 3600)}h ago"
          true -> "#{div(diff, 86_400)}d ago"
        end

      _ ->
        ""
    end
  end

  def upload_error_to_string(:too_large), do: "File is too large (max 20 MB)."
  def upload_error_to_string(:too_many_files), do: "Only one reference image can be attached."
  def upload_error_to_string(:not_accepted), do: "Unsupported file type. Choose a PNG, JPG, or WebP image."
  def upload_error_to_string(other), do: "Upload error: #{inspect(other)}"

  def preset_slug(preset), do: Presets.slug(preset)

  def lightbox_message(messages, id) when is_binary(id) do
    Enum.find(messages, fn m -> m["id"] == id end)
  end

  def lightbox_message(_messages, _id), do: nil

  # Config & safe wrappers

  defp runtime_config do
    scripts_dir = Application.get_env(:studio, :scripts_dir, Path.expand("../../scripts", __DIR__))

    %{
      data_dir: Application.fetch_env!(:studio, :data_dir),
      thread_store: Application.get_env(:studio, :thread_store, ThreadStore),
      job_runner: Application.get_env(:studio, :job_runner, JobRunner),
      downloader: Application.get_env(:studio, :downloader, Downloader),
      pubsub: Application.get_env(:studio, :pubsub, Studio.PubSub),
      downloader_topic: Application.get_env(:studio, :downloader_topic, Downloader.topic()),
      job_global_topic: Application.get_env(:studio, :job_global_topic, JobRunner.global_topic()),
      python_bin:
        Application.get_env(:studio, :python_bin) || System.find_executable("python3") || "python3",
      image_prep_script:
        Application.get_env(:studio, :image_prep_script) || Path.join(scripts_dir, "image_prep.py"),
      hidden_timeout_ms:
        Application.get_env(:studio, :ws_hidden_timeout_ms, @default_hidden_timeout_ms),
      idle_timeout_ms: Application.get_env(:studio, :ws_idle_timeout_ms, @default_idle_timeout_ms)
    }
  end

  defp safe_list_threads(store) do
    ThreadStore.list_threads(store)
  catch
    :exit, _ -> []
  end

  defp safe_dl_status(downloader) do
    Downloader.status(downloader)
  catch
    :exit, _ -> %{busy: false, active_preset: nil, progress: nil, last_error: nil, logs: []}
  end

  defp safe_job_busy?(runner) do
    JobRunner.busy?(runner)
  catch
    :exit, _ -> false
  end

  defp safe_check_status(downloader, presets, opts) do
    Downloader.check_status(downloader, presets, opts)
  catch
    :exit, reason -> {:error, reason}
  end

  defp find_preset(presets, name) do
    Enum.find(presets, &(&1["name"] == name)) || List.first(presets)
  end

  defp thread_messages_busy?(messages) do
    Enum.any?(messages, fn msg -> msg["role"] == "assistant" and in_flight?(msg) end)
  end

  defp maybe_token_opt(""), do: []
  defp maybe_token_opt(nil), do: []
  defp maybe_token_opt(token), do: [token: token]

  defp maybe_hf_token_opt(""), do: []
  defp maybe_hf_token_opt(nil), do: []
  defp maybe_hf_token_opt(token), do: [hf_token: token]

  defp format_job_error(:thread_busy), do: "This thread already has an active job."
  defp format_job_error(:reference_image_required), do: "This preset requires a reference image."
  defp format_job_error(:unknown_preset), do: "Selected preset was not found."
  defp format_job_error(other), do: "Could not queue job: #{inspect_reason(other)}"

  defp inspect_reason(reason) when is_binary(reason), do: reason
  defp inspect_reason(reason), do: inspect(reason)

  defp blank_to_nil(nil), do: nil

  defp blank_to_nil(val) when is_binary(val) do
    trimmed = String.trim(val)
    if trimmed == "", do: nil, else: trimmed
  end

  defp blank_to_nil(val), do: val

  defp stringify_keys(map), do: Map.new(map, fn {k, v} -> {to_string(k), v} end)

  defp parse_int(nil, default, _min, _max), do: default
  defp parse_int("", default, _min, _max), do: default

  defp parse_int(val, default, min_v, max_v) when is_binary(val) do
    case Integer.parse(String.trim(val)) do
      {n, ""} -> n |> max(min_v) |> min(max_v)
      _ -> default
    end
  end

  defp parse_int(val, _default, min_v, max_v) when is_integer(val) do
    val |> max(min_v) |> min(max_v)
  end

  defp parse_int(_, default, _min, _max), do: default

  defp parse_float(nil, default, _min, _max), do: default
  defp parse_float("", default, _min, _max), do: default

  defp parse_float(val, default, min_v, max_v) when is_binary(val) do
    case Float.parse(String.trim(val)) do
      {f, ""} -> f |> max(min_v) |> min(max_v)
      _ -> default
    end
  end

  defp parse_float(val, _default, min_v, max_v) when is_number(val) do
    (val / 1) |> max(min_v) |> min(max_v)
  end

  defp parse_float(_, default, _min, _max), do: default

  defp parse_seed(nil, default), do: default
  defp parse_seed("", _default), do: -1

  defp parse_seed(val, default) when is_binary(val) do
    case Integer.parse(String.trim(val)) do
      {n, ""} when n >= -1 -> n
      _ -> default
    end
  end

  defp parse_seed(val, _default) when is_integer(val) and val >= -1, do: val
  defp parse_seed(_, default), do: default
end
