defmodule Studio.ThreadStore do
  @moduledoc """
  Atomic JSON persistence for chat threads under `<data_dir>/threads/<id>.json`.

  Handles startup reconciliation of interrupted in-flight assistant messages,
  reference-image resolution (fresh upload > explicit branch > auto-chain > none),
  auto-titling, thread listing with thumbnails, renaming, and deletion with
  unreferenced media/sidecar cleanup.
  """

  use GenServer

  alias Studio.AtomicFile

  @in_flight_statuses ~w(downloading queued loading sampling decoding)
  @valid_statuses @in_flight_statuses ++ ~w(done error cancelled)
  @default_title "New chat"
  @thread_id_re ~r/^[A-Za-z0-9_-]+$/

  @type ref_source :: :upload | :branch | :chain | :none

  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name, __MODULE__)
    GenServer.start_link(__MODULE__, opts, name: name)
  end

  @doc "Returns valid assistant message statuses."
  @spec valid_statuses() :: [String.t()]
  def valid_statuses, do: @valid_statuses

  @doc "Returns assistant statuses considered in-flight across restarts."
  @spec in_flight_statuses() :: [String.t()]
  def in_flight_statuses, do: @in_flight_statuses

  @doc "Creates a new empty thread."
  @spec create_thread(GenServer.server(), String.t() | nil) :: {:ok, map()}
  def create_thread(server \\ __MODULE__, title \\ nil) do
    GenServer.call(server, {:create_thread, title})
  end

  @doc "Loads a thread map by ID."
  @spec get_thread(GenServer.server(), String.t()) ::
          {:ok, map()} | {:error, :not_found | :invalid_id}
  def get_thread(server \\ __MODULE__, id) do
    GenServer.call(server, {:get_thread, id})
  end

  @doc """
  Lists thread summaries sorted by `updated_at` descending.

  Each summary includes `id`, `title`, `created_at`, `updated_at`,
  `message_count`, and `thumbnail` (latest completed output or upload).
  """
  @spec list_threads(GenServer.server()) :: [map()]
  def list_threads(server \\ __MODULE__) do
    GenServer.call(server, :list_threads)
  end

  @doc "Renames an existing thread."
  @spec rename_thread(GenServer.server(), String.t(), String.t()) ::
          {:ok, map()} | {:error, :not_found | :invalid_id | :invalid_title}
  def rename_thread(server \\ __MODULE__, id, title) do
    GenServer.call(server, {:rename_thread, id, title})
  end

  @doc """
  Deletes a thread JSON and removes any `/data/uploads/*` or `/data/outputs/*`
  files (plus output `.json` sidecars) not referenced by any remaining thread.
  """
  @spec delete_thread(GenServer.server(), String.t()) ::
          :ok | {:error, :not_found | :invalid_id}
  def delete_thread(server \\ __MODULE__, id) do
    GenServer.call(server, {:delete_thread, id})
  end

  @doc "Appends a user message and returns the updated thread."
  @spec append_user_message(GenServer.server(), String.t(), map()) ::
          {:ok, map()} | {:error, term()}
  def append_user_message(server \\ __MODULE__, thread_id, attrs) do
    GenServer.call(server, {:append_user_message, thread_id, attrs})
  end

  @doc "Appends an assistant message and returns `{:ok, message}`."
  @spec append_assistant_message(GenServer.server(), String.t(), map()) ::
          {:ok, map()} | {:error, term()}
  def append_assistant_message(server \\ __MODULE__, thread_id, attrs) do
    GenServer.call(server, {:append_assistant_message, thread_id, attrs})
  end

  @doc "Merges updates into an existing message inside a thread."
  @spec update_message(GenServer.server(), String.t(), String.t(), map()) ::
          {:ok, map()} | {:error, term()}
  def update_message(server \\ __MODULE__, thread_id, message_id, attrs) do
    GenServer.call(server, {:update_message, thread_id, message_id, attrs})
  end

  @doc """
  Resolves the single reference image for the next turn in `thread_id`.

  Priority:
  1. `detach: true` or `mode: "t2i"` -> `{:none, nil}`
  2. Fresh attachment (`input_image`) -> `{:upload, path}`
  3. Explicit branch (`branch_image`) -> `{:branch, path}`
  4. Latest completed assistant output in thread -> `{:chain, path}`
  5. Otherwise -> `{:none, nil}`
  """
  @spec resolve_reference(GenServer.server(), String.t() | nil, map()) ::
          {ref_source(), String.t() | nil}
  def resolve_reference(server \\ __MODULE__, thread_id, opts \\ %{}) do
    GenServer.call(server, {:resolve_reference, thread_id, opts})
  end

  @doc "Returns true if the thread has any assistant message in an in-flight status."
  @spec thread_busy?(GenServer.server(), String.t()) :: boolean()
  def thread_busy?(server \\ __MODULE__, thread_id) do
    case get_thread(server, thread_id) do
      {:ok, thread} ->
        Enum.any?(thread["messages"] || [], fn msg ->
          msg["role"] == "assistant" and msg["status"] in @in_flight_statuses
        end)

      _ ->
        false
    end
  end

  @doc "Returns the configured `data_dir` for this store."
  @spec data_dir(GenServer.server()) :: Path.t()
  def data_dir(server \\ __MODULE__) do
    GenServer.call(server, :data_dir)
  end

  @doc "Returns the latest completed output image in a thread map, or `nil`."
  @spec latest_output_image(map()) :: String.t() | nil
  def latest_output_image(%{"messages" => messages}) when is_list(messages) do
    messages
    |> Enum.reverse()
    |> Enum.find_value(fn
      %{"role" => "assistant", "status" => "done", "output_image" => img}
      when is_binary(img) and img != "" ->
        img

      _ ->
        nil
    end)
  end

  def latest_output_image(_), do: nil

  @doc "Returns a display thumbnail for a thread map (latest output, else latest upload)."
  @spec thumbnail_for_thread(map()) :: String.t() | nil
  def thumbnail_for_thread(thread) when is_map(thread) do
    case latest_output_image(thread) do
      nil ->
        thread
        |> Map.get("messages", [])
        |> Enum.reverse()
        |> Enum.find_value(fn
          %{"role" => "user", "input_image" => img} when is_binary(img) and img != "" -> img
          _ -> nil
        end)

      img ->
        img
    end
  end

  # GenServer callbacks

  @impl true
  def init(opts) do
    dir = Keyword.get(opts, :data_dir) || Application.fetch_env!(:studio, :data_dir)
    File.mkdir_p!(Path.join(dir, "threads"))
    File.mkdir_p!(Path.join(dir, "uploads"))
    File.mkdir_p!(Path.join(dir, "outputs"))

    reconcile_interrupted(dir)
    {:ok, %{data_dir: dir}}
  end

  @impl true
  def handle_call(:data_dir, _from, state), do: {:reply, state.data_dir, state}

  def handle_call({:create_thread, title}, _from, state) do
    now = iso_now()
    id = generate_id("thr")

    clean_title =
      case title do
        t when is_binary(t) ->
          trimmed = String.trim(t)
          if trimmed == "", do: @default_title, else: trimmed

        _ ->
          @default_title
      end

    thread = %{
      "id" => id,
      "title" => clean_title,
      "created_at" => now,
      "updated_at" => now,
      "messages" => []
    }

    write_thread(state.data_dir, thread)
    {:reply, {:ok, thread}, state}
  end

  def handle_call({:get_thread, id}, _from, state) do
    {:reply, read_thread(state.data_dir, id), state}
  end

  def handle_call(:list_threads, _from, state) do
    summaries =
      state.data_dir
      |> load_all_threads()
      |> Enum.map(fn thread ->
        %{
          "id" => thread["id"],
          "title" => thread["title"] || @default_title,
          "created_at" => thread["created_at"],
          "updated_at" => thread["updated_at"],
          "message_count" => length(thread["messages"] || []),
          "thumbnail" => thumbnail_for_thread(thread)
        }
      end)
      |> Enum.sort_by(&(&1["updated_at"] || ""), :desc)

    {:reply, summaries, state}
  end

  def handle_call({:rename_thread, id, title}, _from, state) do
    clean_title = String.trim(to_string(title || ""))

    if clean_title == "" do
      {:reply, {:error, :invalid_title}, state}
    else
      case read_thread(state.data_dir, id) do
        {:ok, thread} ->
          updated =
            thread
            |> Map.put("title", String.slice(clean_title, 0, 80))
            |> Map.put("updated_at", iso_now())

          write_thread(state.data_dir, updated)
          {:reply, {:ok, updated}, state}

        err ->
          {:reply, err, state}
      end
    end
  end

  def handle_call({:delete_thread, id}, _from, state) do
    with {:ok, target} <- read_thread(state.data_dir, id) do
      path = thread_path(state.data_dir, id)
      File.rm(path)

      remaining_refs =
        state.data_dir
        |> load_all_threads()
        |> Enum.flat_map(&referenced_media/1)
        |> MapSet.new()

      target
      |> referenced_media()
      |> Enum.uniq()
      |> Enum.reject(&MapSet.member?(remaining_refs, &1))
      |> Enum.each(&delete_media_file(state.data_dir, &1))

      {:reply, :ok, state}
    else
      err -> {:reply, err, state}
    end
  end

  def handle_call({:append_user_message, thread_id, attrs}, _from, state) do
    case read_thread(state.data_dir, thread_id) do
      {:ok, thread} ->
        now = iso_now()
        attrs = stringify_keys(attrs)
        params = normalize_params(attrs["params"] || %{})

        msg = %{
          "id" => generate_id("msg"),
          "role" => "user",
          "prompt" => to_string(attrs["prompt"] || ""),
          "negative_prompt" => to_string(attrs["negative_prompt"] || ""),
          "input_image" => blank_to_nil(attrs["input_image"]),
          "parent_image" => blank_to_nil(attrs["parent_image"]),
          "preset" => blank_to_nil(attrs["preset"]),
          "params" => params,
          "created_at" => now
        }

        title =
          if (thread["title"] || @default_title) == @default_title and
               String.trim(msg["prompt"]) != "" do
            auto_title(msg["prompt"])
          else
            thread["title"] || @default_title
          end

        updated =
          thread
          |> Map.put("title", title)
          |> Map.put("updated_at", now)
          |> Map.put("messages", (thread["messages"] || []) ++ [msg])

        write_thread(state.data_dir, updated)
        {:reply, {:ok, updated}, state}

      err ->
        {:reply, err, state}
    end
  end

  def handle_call({:append_assistant_message, thread_id, attrs}, _from, state) do
    case read_thread(state.data_dir, thread_id) do
      {:ok, thread} ->
        now = iso_now()
        attrs = stringify_keys(attrs)
        status = normalize_status(attrs["status"] || "queued")

        msg = %{
          "id" => generate_id("msg"),
          "role" => "assistant",
          "reply_to" => blank_to_nil(attrs["reply_to"]),
          "status" => status,
          "stage" => to_string(attrs["stage"] || status),
          "progress" => attrs["progress"] || 0,
          "job_id" => blank_to_nil(attrs["job_id"]),
          "preset" => blank_to_nil(attrs["preset"]),
          "output_image" => blank_to_nil(attrs["output_image"]),
          "seed" => attrs["seed"],
          "elapsed_sec" => attrs["elapsed_sec"],
          "error" => blank_to_nil(attrs["error"]),
          "created_at" => now,
          "finished_at" => blank_to_nil(attrs["finished_at"])
        }

        updated =
          thread
          |> Map.put("updated_at", now)
          |> Map.put("messages", (thread["messages"] || []) ++ [msg])

        write_thread(state.data_dir, updated)
        {:reply, {:ok, msg}, state}

      err ->
        {:reply, err, state}
    end
  end

  def handle_call({:update_message, thread_id, message_id, attrs}, _from, state) do
    case read_thread(state.data_dir, thread_id) do
      {:ok, thread} ->
        attrs = stringify_keys(attrs)
        now = iso_now()

        {updated_messages, found} =
          Enum.map_reduce(thread["messages"] || [], false, fn msg, acc ->
            if msg["id"] == message_id do
              merged =
                msg
                |> Map.merge(attrs)
                |> then(fn m ->
                  if Map.has_key?(attrs, "status"),
                    do: Map.put(m, "status", normalize_status(attrs["status"])),
                    else: m
                end)

              {merged, true}
            else
              {msg, acc}
            end
          end)

        if found do
          updated =
            thread
            |> Map.put("messages", updated_messages)
            |> Map.put("updated_at", now)

          write_thread(state.data_dir, updated)
          updated_msg = Enum.find(updated_messages, &(&1["id"] == message_id))
          {:reply, {:ok, updated_msg}, state}
        else
          {:reply, {:error, :message_not_found}, state}
        end

      err ->
        {:reply, err, state}
    end
  end

  def handle_call({:resolve_reference, thread_id, opts}, _from, state) do
    opts = opts || %{}
    detach = Map.get(opts, :detach) || Map.get(opts, "detach") || false
    mode = (Map.get(opts, :mode) || Map.get(opts, "mode") || "both") |> to_string()
    input_image = blank_to_nil(Map.get(opts, :input_image) || Map.get(opts, "input_image"))
    branch_image = blank_to_nil(Map.get(opts, :branch_image) || Map.get(opts, "branch_image"))

    result =
      cond do
        detach or mode == "t2i" ->
          {:none, nil}

        is_binary(input_image) ->
          {:upload, input_image}

        is_binary(branch_image) ->
          {:branch, branch_image}

        is_binary(thread_id) ->
          case read_thread(state.data_dir, thread_id) do
            {:ok, thread} ->
              case latest_output_image(thread) do
                nil -> {:none, nil}
                img -> {:chain, img}
              end

            _ ->
              {:none, nil}
          end

        true ->
          {:none, nil}
      end

    {:reply, result, state}
  end

  # Internal helpers

  defp reconcile_interrupted(data_dir) do
    now = iso_now()

    for thread <- load_all_threads(data_dir) do
      {messages, changed} =
        Enum.map_reduce(thread["messages"] || [], false, fn msg, acc ->
          if msg["role"] == "assistant" and msg["status"] in @in_flight_statuses do
            updated =
              Map.merge(msg, %{
                "status" => "error",
                "stage" => "error",
                "error" => "Interrupted by container restart",
                "finished_at" => now
              })

            {updated, true}
          else
            {msg, acc}
          end
        end)

      if changed do
        updated_thread =
          thread
          |> Map.put("messages", messages)
          |> Map.put("updated_at", now)

        write_thread(data_dir, updated_thread)
      end
    end
  end

  defp load_all_threads(data_dir) do
    threads_dir = Path.join(data_dir, "threads")

    case File.ls(threads_dir) do
      {:ok, entries} ->
        entries
        |> Enum.filter(&String.ends_with?(&1, ".json"))
        |> Enum.reduce([], fn entry, acc ->
          path = Path.join(threads_dir, entry)

          with {:ok, raw} <- File.read(path),
               {:ok, %{"id" => _} = decoded} <- Jason.decode(raw) do
            [decoded | acc]
          else
            _ -> acc
          end
        end)

      _ ->
        []
    end
  end

  defp read_thread(data_dir, id) when is_binary(id) do
    if valid_id?(id) do
      path = thread_path(data_dir, id)

      case File.read(path) do
        {:ok, raw} ->
          case Jason.decode(raw) do
            {:ok, decoded} when is_map(decoded) -> {:ok, decoded}
            _ -> {:error, :corrupt}
          end

        {:error, :enoent} ->
          {:error, :not_found}

        {:error, reason} ->
          {:error, reason}
      end
    else
      {:error, :invalid_id}
    end
  end

  defp read_thread(_data_dir, _id), do: {:error, :invalid_id}

  defp write_thread(data_dir, %{"id" => id} = thread) do
    AtomicFile.write_json!(thread_path(data_dir, id), thread)
  end

  defp thread_path(data_dir, id), do: Path.join([data_dir, "threads", "#{id}.json"])

  defp valid_id?(id), do: Regex.match?(@thread_id_re, id)

  defp referenced_media(%{"messages" => messages}) when is_list(messages) do
    Enum.flat_map(messages, fn msg ->
      [msg["input_image"], msg["parent_image"], msg["output_image"]]
      |> Enum.filter(&(is_binary(&1) and &1 != ""))
    end)
  end

  defp referenced_media(_), do: []

  defp delete_media_file(data_dir, rel) do
    with [prefix, name] when prefix in ["uploads", "outputs"] <- Path.split(rel),
         false <- name in [".", "..", ""] do
      abs = Path.join([data_dir, prefix, name])
      File.rm(abs)

      if prefix == "outputs" and String.ends_with?(name, ".png") do
        sidecar = Path.join([data_dir, prefix, Path.rootname(name) <> ".json"])
        File.rm(sidecar)
      end
    else
      _ -> :ok
    end
  end

  defp normalize_params(params) when is_map(params) do
    p = stringify_keys(params)

    %{
      "width" => p["width"],
      "height" => p["height"],
      "steps" => p["steps"],
      "cfg_scale" => p["cfg_scale"],
      "guidance" => p["guidance"],
      "seed" => p["seed"] || -1
    }
  end

  defp normalize_status(status) do
    s = to_string(status)
    if s in @valid_statuses, do: s, else: "error"
  end

  defp auto_title(prompt) do
    prompt
    |> String.trim()
    |> String.replace(~r/\s+/, " ")
    |> String.slice(0, 48)
  end

  defp generate_id(prefix) do
    stamp =
      DateTime.utc_now()
      |> Calendar.strftime("%Y%m%dT%H%M%SZ")

    rand = Base.encode16(:crypto.strong_rand_bytes(4), case: :lower)
    "#{prefix}_#{stamp}_#{rand}"
  end

  defp iso_now do
    DateTime.utc_now()
    |> DateTime.truncate(:second)
    |> DateTime.to_iso8601()
  end

  defp blank_to_nil(nil), do: nil

  defp blank_to_nil(val) when is_binary(val) do
    trimmed = String.trim(val)
    if trimmed == "", do: nil, else: trimmed
  end

  defp blank_to_nil(val), do: val

  defp stringify_keys(map) do
    Map.new(map, fn {k, v} -> {to_string(k), v} end)
  end
end
