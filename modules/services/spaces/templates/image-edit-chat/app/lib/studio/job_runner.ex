defmodule Studio.JobRunner do
  @moduledoc """
  FIFO GPU job queue GenServer coordinating downloads, `sd-server` submission,
  polling, output/sidecar persistence, `ThreadStore` updates, and PubSub events.

  PubSub topics:
  - `Studio.JobRunner.topic(thread_id)` (`"thread:<id>"`)
  - `Studio.JobRunner.global_topic()` (`"jobs"`)

  Events:
  - `{:job_update, thread_id, assistant_message}`
  - `{:job_progress, thread_id, assistant_message_id, %{stage: ..., progress: ..., rate_mbps: ...}}`
  """

  use GenServer
  require Logger

  alias Studio.{AtomicFile, Downloader, MediaPath, Presets, SdClient, SdServer, ThreadStore}

  @global_topic "jobs"
  @max_seed 2_147_483_647

  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name, __MODULE__)
    GenServer.start_link(__MODULE__, opts, name: name)
  end

  @doc "Global PubSub topic for job lifecycle events."
  @spec global_topic() :: String.t()
  def global_topic, do: @global_topic

  @doc "Per-thread PubSub topic for job lifecycle events."
  @spec topic(String.t()) :: String.t()
  def topic(thread_id), do: "thread:#{thread_id}"

  @doc """
  Enqueues a new generation turn in `thread_id`.

  Accepts string- or atom-keyed `attrs`:
  - `"prompt"` (required string)
  - `"negative_prompt"` (optional)
  - `"preset"` (optional; defaults to last-used preset)
  - `"input_image"` (optional fresh upload relative path, e.g. `"uploads/abc.png"`)
  - `"branch_image"` (optional explicit branch target relative path)
  - `"detach"` (optional boolean forcing T2I)
  - `"params"` (`width`, `height`, `steps`, `cfg_scale`, `guidance`, `seed`)
  - `"hf_token"` (optional in-memory HF token, never persisted or logged)
  """
  @spec enqueue(GenServer.server(), String.t(), map(), keyword()) ::
          {:ok, %{user_message: map(), assistant_message: map(), thread: map()}}
          | {:error, :thread_busy | :reference_image_required | :unknown_preset | term()}
  def enqueue(server \\ __MODULE__, thread_id, attrs, opts \\ []) do
    GenServer.call(server, {:enqueue, thread_id, attrs, opts})
  end

  @doc "Cancels the queued or active job for `thread_id`."
  @spec cancel(GenServer.server(), String.t()) :: :ok | {:error, :not_found}
  def cancel(server \\ __MODULE__, thread_id) do
    GenServer.call(server, {:cancel, thread_id})
  end

  @doc "Retries an errored/cancelled assistant turn as a new turn with identical inputs."
  @spec retry(GenServer.server(), String.t(), String.t(), keyword()) ::
          {:ok, map()} | {:error, term()}
  def retry(server \\ __MODULE__, thread_id, assistant_message_id, opts \\ []) do
    GenServer.call(server, {:retry, thread_id, assistant_message_id, opts, :same_seed})
  end

  @doc "Regenerates a completed turn with the same prompt/ref/preset and a fresh random seed."
  @spec regenerate(GenServer.server(), String.t(), String.t(), keyword()) ::
          {:ok, map()} | {:error, term()}
  def regenerate(server \\ __MODULE__, thread_id, assistant_message_id, opts \\ []) do
    GenServer.call(server, {:retry, thread_id, assistant_message_id, opts, :new_seed})
  end

  @doc "Returns true when a job is currently running or queued."
  @spec busy?(GenServer.server()) :: boolean()
  def busy?(server \\ __MODULE__) do
    GenServer.call(server, :busy?)
  end

  @doc "Returns queue and active job status snapshot."
  @spec status(GenServer.server()) :: map()
  def status(server \\ __MODULE__) do
    GenServer.call(server, :status)
  end

  # GenServer callbacks

  @impl true
  def init(opts) do
    pubsub = Keyword.get(opts, :pubsub, Studio.PubSub)
    sd_topic = Keyword.get(opts, :sd_server_topic, SdServer.topic())
    dl_topic = Keyword.get(opts, :downloader_topic, Downloader.topic())

    Phoenix.PubSub.subscribe(pubsub, sd_topic)
    Phoenix.PubSub.subscribe(pubsub, dl_topic)

    data_dir = Keyword.get(opts, :data_dir) || Application.fetch_env!(:studio, :data_dir)
    sd_model_dir =
      Keyword.get(opts, :sd_model_dir) ||
        Application.get_env(:studio, :sd_model_dir) ||
        Path.join(data_dir, "sd-models")
    default_outputs_dir = Path.join(data_dir, "outputs")
    extra_output_dirs = Keyword.get(opts, :allowed_output_dirs, [])

    state = %{
      data_dir: data_dir,
      sd_model_dir: sd_model_dir,
      allowed_output_dirs: [default_outputs_dir | extra_output_dirs],
      thread_store: Keyword.get(opts, :thread_store, ThreadStore),
      downloader: Keyword.get(opts, :downloader, Downloader),
      pubsub: pubsub,
      sd_client_opts: Keyword.get(opts, :sd_client_opts, []),
      poll_interval_ms: Keyword.get(opts, :poll_interval_ms, 500),
      queue: :queue.new(),
      active: nil,
      poll_timer: nil
    }

    {:ok, state}
  end

  @impl true
  def handle_call(:busy?, _from, state) do
    {:reply, not is_nil(state.active) or not :queue.is_empty(state.queue), state}
  end

  def handle_call(:status, _from, state) do
    snapshot = %{
      busy: not is_nil(state.active) or not :queue.is_empty(state.queue),
      active_thread_id: state.active && state.active.thread_id,
      active_message_id: state.active && state.active.assistant_id,
      active_stage: state.active && state.active.stage,
      queue_length: :queue.len(state.queue)
    }

    {:reply, snapshot, state}
  end

  def handle_call({:enqueue, thread_id, attrs, _opts}, _from, state) do
    case do_enqueue(state, thread_id, attrs) do
      {:ok, reply, new_state} -> {:reply, {:ok, reply}, maybe_start_next(new_state)}
      {:error, reason} -> {:reply, {:error, reason}, state}
    end
  end

  def handle_call({:retry, thread_id, assistant_id, opts, seed_mode}, _from, state) do
    with {:ok, thread} <- ThreadStore.get_thread(state.thread_store, thread_id),
         %{"role" => "assistant", "reply_to" => reply_to} <-
           Enum.find(thread["messages"] || [], &(&1["id"] == assistant_id)),
         %{"role" => "user"} = user_msg <-
           Enum.find(thread["messages"] || [], &(&1["id"] == reply_to)) do
      base_params = user_msg["params"] || %{}
      params = if seed_mode == :new_seed, do: Map.put(base_params, "seed", -1), else: base_params

      ref_attr =
        cond do
          is_binary(user_msg["input_image"]) -> %{"input_image" => user_msg["input_image"]}
          is_binary(user_msg["parent_image"]) -> %{"branch_image" => user_msg["parent_image"]}
          true -> %{"detach" => true}
        end

      attrs =
        %{
          "prompt" => user_msg["prompt"],
          "negative_prompt" => user_msg["negative_prompt"] || "",
          "preset" => user_msg["preset"],
          "params" => params,
          "hf_token" => Keyword.get(opts, :hf_token)
        }
        |> Map.merge(ref_attr)

      case do_enqueue(state, thread_id, attrs) do
        {:ok, reply, new_state} -> {:reply, {:ok, reply}, maybe_start_next(new_state)}
        {:error, reason} -> {:reply, {:error, reason}, state}
      end
    else
      _ -> {:reply, {:error, :not_found}, state}
    end
  end

  def handle_call({:cancel, thread_id}, _from, state) do
    cond do
      match?(%{thread_id: ^thread_id}, state.active) ->
        {:reply, :ok, cancel_active(state)}

      queued_has_thread?(state.queue, thread_id) ->
        {cancelled_jobs, remaining} = partition_queue(state.queue, thread_id)

        for job <- cancelled_jobs do
          finish_message(state, job, %{
            "status" => "cancelled",
            "stage" => "cancelled",
            "finished_at" => iso_now()
          })
        end

        {:reply, :ok, %{state | queue: remaining}}

      true ->
        {:reply, {:error, :not_found}, state}
    end
  end

  @impl true
  def handle_info({:downloader, :progress, progress}, %{active: %{stage: "downloading"} = active} = state) do
    if progress.preset == active.preset_slug do
      msg =
        update_message(state, active, %{
          "status" => "downloading",
          "stage" => "downloading",
          "progress" => progress.percent
        })

      Phoenix.PubSub.broadcast(
        state.pubsub,
        topic(active.thread_id),
        {:job_progress, active.thread_id, active.assistant_id,
         %{
           stage: "downloading",
           progress: progress.percent,
           rate_mbps: progress.rate_mbps,
           eta_sec: Map.get(progress, :eta_sec),
           file_index: Map.get(progress, :file_index),
           file_count: Map.get(progress, :file_count),
           file: Map.get(progress, :file)
         }}
      )

      if msg, do: broadcast_update(state, active.thread_id, msg)
    end

    {:noreply, state}
  end

  def handle_info({:downloader_result, ref, {:ok, _done}}, %{active: %{download_ref: ref} = active} = state) do
    new_active = %{active | download_ref: nil}
    {:noreply, submit_to_sd(%{state | active: new_active})}
  end

  def handle_info({:downloader_result, ref, {:error, :cancelled}}, %{active: %{download_ref: ref} = active} = state) do
    finish_message(state, active, %{
      "status" => "cancelled",
      "stage" => "cancelled",
      "finished_at" => iso_now()
    })

    {:noreply, maybe_start_next(%{state | active: nil})}
  end

  def handle_info({:downloader_result, ref, {:error, reason}}, %{active: %{download_ref: ref} = active} = state) do
    finish_message(state, active, %{
      "status" => "error",
      "stage" => "error",
      "error" => "Download failed: #{inspect_reason(reason)}",
      "finished_at" => iso_now()
    })

    {:noreply, maybe_start_next(%{state | active: nil})}
  end

  def handle_info(:poll_job, %{active: %{job_id: job_id} = active} = state) when is_binary(job_id) do
    case SdClient.get_job(job_id, state.sd_client_opts) do
      {:ok, job_resp} ->
        handle_poll_response(state, active, job_resp)

      {:error, reason} ->
        Logger.warning("Job poll failed for #{job_id}: #{inspect(reason)}")
        finish_message(state, active, %{
          "status" => "error",
          "stage" => "error",
          "error" => "sd-server error: #{inspect_reason(reason)}",
          "finished_at" => iso_now()
        })

        {:noreply, maybe_start_next(clear_poll_timer(%{state | active: nil}))}
    end
  end

  def handle_info({:sd_server, :crashed, exit_status}, %{active: %{} = active} = state) do
    if active.job_id || active.stage in ["loading", "sampling", "decoding"] do
      finish_message(state, active, %{
        "status" => "error",
        "stage" => "error",
        "error" => "sd-server crashed (exit #{inspect(exit_status)})",
        "finished_at" => iso_now()
      })

      {:noreply, maybe_start_next(clear_poll_timer(%{state | active: nil}))}
    else
      {:noreply, state}
    end
  end

  def handle_info(_msg, state), do: {:noreply, state}

  # Internal helpers

  defp do_enqueue(state, thread_id, attrs) do
    attrs = stringify_keys(attrs)

    cond do
      thread_active_or_queued?(state, thread_id) ->
        {:error, :thread_busy}

      true ->
        preset_name =
          blank_to_nil(attrs["preset"]) || Presets.last_preset(data_dir: state.data_dir)

        case Presets.get(preset_name, data_dir: state.data_dir) do
          nil ->
            {:error, :unknown_preset}

          preset ->
            mode = preset["mode"] || "both"
            detach = attrs["detach"] == true
            input_image = blank_to_nil(attrs["input_image"])
            branch_image = blank_to_nil(attrs["branch_image"])

            {_ref_source, ref_image} =
              ThreadStore.resolve_reference(state.thread_store, thread_id, %{
                mode: mode,
                detach: detach,
                input_image: input_image,
                branch_image: branch_image
              })

            if mode == "edit" and is_nil(ref_image) do
              {:error, :reference_image_required}
            else
              parent_image = if is_nil(input_image), do: ref_image, else: nil
              params = merge_params(preset, attrs["params"] || %{})

              with {:ok, thread_after_user} <-
                     ThreadStore.append_user_message(state.thread_store, thread_id, %{
                       "prompt" => attrs["prompt"] || "",
                       "negative_prompt" => attrs["negative_prompt"] || "",
                       "input_image" => input_image,
                       "parent_image" => parent_image,
                       "preset" => preset_name,
                       "params" => params
                     }),
                   user_msg <- List.last(thread_after_user["messages"]),
                   {:ok, asst_msg} <-
                     ThreadStore.append_assistant_message(state.thread_store, thread_id, %{
                       "reply_to" => user_msg["id"],
                       "status" => "queued",
                       "stage" => "queued",
                       "progress" => 0,
                       "preset" => preset_name
                     }),
                   {:ok, full_thread} <- ThreadStore.get_thread(state.thread_store, thread_id) do
                job = %{
                  thread_id: thread_id,
                  user_id: user_msg["id"],
                  assistant_id: asst_msg["id"],
                  prompt: String.trim(to_string(attrs["prompt"] || "")),
                  negative_prompt: String.trim(to_string(attrs["negative_prompt"] || "")),
                  preset: preset,
                  preset_name: preset_name,
                  preset_slug: Presets.slug(preset),
                  ref_image: ref_image,
                  task: if(ref_image, do: "edit", else: "t2i"),
                  params: params,
                  hf_token: blank_to_nil(attrs["hf_token"]),
                  stage: "queued",
                  download_ref: nil,
                  job_id: nil,
                  seed: resolve_seed(params["seed"]),
                  started_at: System.monotonic_time(:millisecond)
                }

                broadcast_update(state, thread_id, asst_msg)

                new_state = %{state | queue: :queue.in(job, state.queue)}

                reply = %{
                  user_message: user_msg,
                  assistant_message: asst_msg,
                  thread: full_thread
                }

                {:ok, reply, new_state}
              end
            end
        end
    end
  end

  defp maybe_start_next(%{active: nil} = state) do
    case :queue.out(state.queue) do
      {:empty, _} ->
        state

      {{:value, job}, rest} ->
        job = %{job | started_at: System.monotonic_time(:millisecond)}
        state = %{state | queue: rest, active: job}

        if recipe_ready?(state.sd_model_dir, job.preset_slug) do
          submit_to_sd(state)
        else
          start_download(state)
        end
    end
  end

  defp maybe_start_next(state), do: state

  defp start_download(%{active: active} = state) do
    case Downloader.fetch_preset(state.downloader, active.preset,
           token: active.hf_token,
           notify_to: self()
         ) do
      {:ok, ref} ->
        updated = %{active | stage: "downloading", download_ref: ref, hf_token: nil}

        if msg =
             update_message(state, updated, %{
               "status" => "downloading",
               "stage" => "downloading",
               "progress" => 0
             }) do
          broadcast_update(state, updated.thread_id, msg)
        end

        %{state | active: updated}

      {:error, reason} ->
        finish_message(state, active, %{
          "status" => "error",
          "stage" => "error",
          "error" => "Could not start download: #{inspect_reason(reason)}",
          "finished_at" => iso_now()
        })

        maybe_start_next(%{state | active: nil})
    end
  end

  defp submit_to_sd(%{active: active} = state) do
    payload = build_sd_payload(state.data_dir, active)

    case SdClient.submit_img_gen(payload, state.sd_client_opts) do
      {:ok, resp} ->
        job_id = resp["job_id"] || resp["id"]
        updated = %{active | job_id: job_id, stage: "loading", hf_token: nil}

        if msg =
             update_message(state, updated, %{
               "status" => "loading",
               "stage" => "loading",
               "progress" => 0,
               "job_id" => job_id
             }) do
          broadcast_update(state, updated.thread_id, msg)
        end

        timer = Process.send_after(self(), :poll_job, state.poll_interval_ms)
        %{state | active: updated, poll_timer: timer}

      {:error, reason} ->
        finish_message(state, active, %{
          "status" => "error",
          "stage" => "error",
          "error" => "Submit failed: #{inspect_reason(reason)}",
          "finished_at" => iso_now()
        })

        maybe_start_next(%{state | active: nil})
    end
  end

  defp handle_poll_response(state, active, resp) do
    raw_status = resp["status"] |> to_string() |> String.downcase()

    cond do
      raw_status in ["done", "completed", "succeeded"] ->
        complete_job(state, active, resp)

      raw_status in ["cancelled", "canceled"] ->
        finish_message(state, active, %{
          "status" => "cancelled",
          "stage" => "cancelled",
          "finished_at" => iso_now()
        })

        {:noreply, maybe_start_next(clear_poll_timer(%{state | active: nil}))}

      raw_status in ["error", "failed"] ->
        err_msg = format_sd_error(resp["error"], resp["message"])

        finish_message(state, active, %{
          "status" => "error",
          "stage" => "error",
          "error" => err_msg,
          "finished_at" => iso_now()
        })

        {:noreply, maybe_start_next(clear_poll_timer(%{state | active: nil}))}

      true ->
        {stage, progress, step, total_steps} = parse_progress(resp["progress"], raw_status)
        updated = %{active | stage: stage}

        if msg =
             update_message(state, updated, %{
               "status" => stage,
               "stage" => stage,
               "progress" => progress
             }) do
          broadcast_update(state, updated.thread_id, msg)
        end

        progress_payload =
          %{stage: stage, progress: progress, rate_mbps: nil}
          |> then(fn payload ->
            if is_integer(step) and is_integer(total_steps) do
              Map.merge(payload, %{step: step, total_steps: total_steps})
            else
              payload
            end
          end)

        Phoenix.PubSub.broadcast(
          state.pubsub,
          topic(updated.thread_id),
          {:job_progress, updated.thread_id, updated.assistant_id, progress_payload}
        )

        timer = Process.send_after(self(), :poll_job, state.poll_interval_ms)
        {:noreply, %{state | active: updated, poll_timer: timer}}
    end
  end

  defp complete_job(state, active, resp) do
    elapsed_sec =
      Float.round(max(System.monotonic_time(:millisecond) - active.started_at, 0) / 1000.0, 2)

    case ThreadStore.get_thread(state.thread_store, active.thread_id) do
      {:ok, _thread} ->
        case extract_png_bytes(resp, state.allowed_output_dirs) do
          {:ok, png_bytes} ->
            rel_path = save_output_with_sidecar(state.data_dir, active, png_bytes, elapsed_sec)

            finish_message(state, active, %{
              "status" => "done",
              "stage" => "done",
              "progress" => 100,
              "output_image" => rel_path,
              "seed" => active.seed,
              "elapsed_sec" => elapsed_sec,
              "error" => nil,
              "finished_at" => iso_now()
            })

          {:error, reason} ->
            finish_message(state, active, %{
              "status" => "error",
              "stage" => "error",
              "error" => "Could not decode output image: #{inspect_reason(reason)}",
              "finished_at" => iso_now()
            })
        end

      {:error, reason} ->
        Logger.info("Skipping output save for missing thread #{active.thread_id}: #{inspect(reason)}")
    end

    {:noreply, maybe_start_next(clear_poll_timer(%{state | active: nil}))}
  end

  defp cancel_active(%{active: active} = state) do
    state = clear_poll_timer(state)

    if is_reference(active.download_ref) do
      Downloader.cancel(state.downloader)
    end

    if is_binary(active.job_id) do
      SdClient.cancel_job(active.job_id, state.sd_client_opts)
    end

    finish_message(state, active, %{
      "status" => "cancelled",
      "stage" => "cancelled",
      "finished_at" => iso_now()
    })

    maybe_start_next(%{state | active: nil})
  end

  defp build_sd_payload(data_dir, active) do
    params = active.params
    preset = active.preset

    lora =
      case blank_to_nil(preset["lora_file"]) do
        nil ->
          nil

        lora_file ->
          safe_name = sanitize_filename(lora_file)
          [%{"path" => safe_name, "multiplier" => preset["lora_scale"] || 1.0}]
      end

    ref_images =
      case active.ref_image do
        nil ->
          nil

        rel ->
          with {:ok, abs} <- MediaPath.resolve_safe(data_dir, rel),
               {:ok, bytes} <- File.read(abs) do
            ["data:image/png;base64," <> Base.encode64(bytes)]
          else
            {:error, reason} ->
              Logger.warning("Skipping unsafe or unreadable ref_image #{inspect(rel)}: #{inspect(reason)}")
              nil
          end
      end

    %{
      "model" => active.preset_slug,
      "prompt" => active.prompt,
      "negative_prompt" => active.negative_prompt,
      "width" => params["width"],
      "height" => params["height"],
      "steps" => params["steps"],
      "cfg_scale" => params["cfg_scale"],
      "guidance" => params["guidance"],
      "sampler" => params["sampler"] || preset["sampler"] || "euler",
      "seed" => active.seed,
      "lora" => lora,
      "ref_images" => ref_images,
      "model_args" => blank_to_nil(preset["extra_model_args"])
    }
  end

  defp save_output_with_sidecar(data_dir, active, png_bytes, elapsed_sec) do
    outputs_dir = Path.join(data_dir, "outputs")
    stamp = DateTime.utc_now() |> Calendar.strftime("%Y%m%dT%H%M%SZ")
    stem = unique_output_stem(outputs_dir, "#{stamp}-#{active.seed}")
    filename = "#{stem}.png"
    rel_path = "outputs/#{filename}"
    png_path = Path.join(outputs_dir, filename)
    json_path = Path.join(outputs_dir, "#{stem}.json")

    AtomicFile.write!(png_path, png_bytes)

    base_meta = %{
      "task" => active.task,
      "preset" => active.preset_name,
      "prompt" => active.prompt,
      "negative_prompt" => active.negative_prompt,
      "width" => active.params["width"],
      "height" => active.params["height"],
      "steps" => active.params["steps"],
      "cfg_scale" => active.params["cfg_scale"],
      "guidance" => active.params["guidance"],
      "strength" => 1.0,
      "seed" => active.seed,
      "elapsed_sec" => elapsed_sec
    }

    meta =
      case {blank_to_nil(active.preset["lora_repo"]), blank_to_nil(active.preset["lora_file"])} do
        {nil, nil} ->
          base_meta

        {repo, file} ->
          base_meta
          |> Map.put("lora_repo", repo || "")
          |> Map.put("lora_file", file || "")
          |> Map.put("lora_scale", active.preset["lora_scale"] || 1.0)
      end

    AtomicFile.write_json!(json_path, meta)
    rel_path
  end

  defp unique_output_stem(outputs_dir, base_stem, counter \\ 1) do
    candidate = if counter == 1, do: base_stem, else: "#{base_stem}-#{counter}"
    png_path = Path.join(outputs_dir, "#{candidate}.png")
    json_path = Path.join(outputs_dir, "#{candidate}.json")

    if File.exists?(png_path) or File.exists?(json_path) do
      unique_output_stem(outputs_dir, base_stem, counter + 1)
    else
      candidate
    end
  end

  defp extract_png_bytes(%{"result" => %{} = result}, allowed_dirs),
    do: extract_png_bytes(result, allowed_dirs)

  defp extract_png_bytes(%{"images" => [first | _]}, _allowed_dirs), do: decode_image_entry(first)
  defp extract_png_bytes(%{"data" => [first | _]}, _allowed_dirs), do: decode_image_entry(first)
  defp extract_png_bytes(%{"image" => img}, _allowed_dirs), do: decode_image_entry(img)

  defp extract_png_bytes(%{"output_path" => path}, allowed_dirs) when is_binary(path) do
    case MediaPath.confine_to_dirs(path, allowed_dirs) do
      {:ok, safe_path} -> File.read(safe_path)
      {:error, reason} -> {:error, reason}
    end
  end

  defp extract_png_bytes(_, _allowed_dirs), do: {:error, :missing_image}

  defp decode_image_entry(%{"b64_json" => b64}) when is_binary(b64), do: decode_base64(b64)
  defp decode_image_entry(%{"url" => url}) when is_binary(url), do: decode_base64(url)
  defp decode_image_entry(b64) when is_binary(b64), do: decode_base64(b64)
  defp decode_image_entry(_), do: {:error, :invalid_image_entry}

  defp decode_base64("data:" <> rest) do
    case String.split(rest, ",", parts: 2) do
      [_header, data] -> Base.decode64(data)
      _ -> {:error, :invalid_data_uri}
    end
  end

  defp decode_base64(raw), do: Base.decode64(raw)

  defp recipe_ready?(sd_model_dir, slug) do
    File.regular?(Path.join([sd_model_dir, "recipes", "#{slug}.json"]))
  end

  defp merge_params(preset, attrs) do
    a = stringify_keys(attrs)
    defaults = Presets.default_params(preset)

    %{
      "width" => a["width"] || 768,
      "height" => a["height"] || 768,
      "steps" => a["steps"] || defaults["steps"],
      "cfg_scale" => a["cfg_scale"] || defaults["cfg_scale"],
      "guidance" => a["guidance"] || defaults["guidance"],
      "sampler" => a["sampler"] || defaults["sampler"],
      "seed" => a["seed"] || -1
    }
  end

  defp resolve_seed(seed) when is_integer(seed) and seed >= 0, do: seed
  defp resolve_seed(_), do: :rand.uniform(@max_seed)

  defp map_stage("loading"), do: "loading"
  defp map_stage("decoding"), do: "decoding"
  defp map_stage("sampling"), do: "sampling"
  defp map_stage("running"), do: "sampling"
  defp map_stage("queued"), do: "loading"
  defp map_stage(_), do: "sampling"

  defp parse_progress(%{} = prog, raw_status) do
    stage =
      case blank_to_nil(prog["stage"]) do
        s when is_binary(s) -> s |> String.trim() |> String.downcase() |> map_stage()
        _ -> map_stage(raw_status)
      end

    completed = prog["completed"]
    total = prog["total"]

    progress =
      if is_number(completed) and completed >= 0 and is_number(total) and total > 0 do
        (completed * 100 / total) |> round() |> max(0) |> min(100)
      else
        normalize_progress(prog["percent"] || prog["progress"])
      end

    {step, total_steps} =
      if prog["unit"] == "steps" and is_number(completed) and is_number(total) and total > 0 do
        {round(completed), round(total)}
      else
        {nil, nil}
      end

    {stage, progress, step, total_steps}
  end

  defp parse_progress(raw_progress, raw_status) do
    {map_stage(raw_status), normalize_progress(raw_progress), nil, nil}
  end

  defp normalize_progress(n) when is_number(n), do: n |> round() |> max(0) |> min(100)
  defp normalize_progress(_), do: 0

  defp finish_message(state, job, attrs) do
    if msg = update_message(state, job, attrs) do
      broadcast_update(state, job.thread_id, msg)
    end
  end

  defp update_message(state, job, attrs) do
    case ThreadStore.update_message(state.thread_store, job.thread_id, job.assistant_id, attrs) do
      {:ok, msg} -> msg
      _ -> nil
    end
  end

  defp broadcast_update(state, thread_id, msg) do
    Phoenix.PubSub.broadcast(state.pubsub, topic(thread_id), {:job_update, thread_id, msg})
    Phoenix.PubSub.broadcast(state.pubsub, @global_topic, {:job_update, thread_id, msg})
  end

  defp thread_active_or_queued?(state, thread_id) do
    match?(%{thread_id: ^thread_id}, state.active) or queued_has_thread?(state.queue, thread_id)
  end

  defp queued_has_thread?(queue, thread_id) do
    queue |> :queue.to_list() |> Enum.any?(&(&1.thread_id == thread_id))
  end

  defp partition_queue(queue, thread_id) do
    {cancelled, keep} =
      queue
      |> :queue.to_list()
      |> Enum.split_with(&(&1.thread_id == thread_id))

    {cancelled, :queue.from_list(keep)}
  end

  defp clear_poll_timer(%{poll_timer: timer} = state) when is_reference(timer) do
    Process.cancel_timer(timer)
    %{state | poll_timer: nil}
  end

  defp clear_poll_timer(state), do: state

  defp sanitize_filename(filename) do
    filename
    |> Path.basename()
    |> String.replace(~r/[^A-Za-z0-9._-]+/, "_")
    |> String.trim("_.")
    |> case do
      "" -> "model"
      clean -> clean
    end
  end

  defp iso_now do
    DateTime.utc_now() |> DateTime.truncate(:second) |> DateTime.to_iso8601()
  end

  defp format_sd_error(err, fallback_msg) do
    case err do
      %{} = map ->
        msg = blank_to_nil(map["message"])
        code = blank_to_nil(map["code"])

        cond do
          is_binary(msg) and is_binary(code) -> "#{msg} (#{code})"
          is_binary(msg) -> msg
          is_binary(code) -> code
          true -> inspect_reason(map)
        end

      bin when is_binary(bin) ->
        blank_to_nil(bin) || format_sd_error(nil, fallback_msg)

      nil ->
        case fallback_msg do
          bin when is_binary(bin) -> blank_to_nil(bin) || "Generation failed"
          nil -> "Generation failed"
          other -> inspect_reason(other)
        end

      other ->
        inspect_reason(other)
    end
  end

  defp inspect_reason(reason) when is_binary(reason), do: reason
  defp inspect_reason(reason), do: inspect(reason)

  defp blank_to_nil(nil), do: nil

  defp blank_to_nil(val) when is_binary(val) do
    trimmed = String.trim(val)
    if trimmed == "", do: nil, else: trimmed
  end

  defp blank_to_nil(val), do: val

  defp stringify_keys(map), do: Map.new(map, fn {k, v} -> {to_string(k), v} end)
end
