defmodule Studio.SdServer do
  @moduledoc """
  OTP-supervised owner of the persistent `sd-server` OS process.

  Spawns `sd-server`, polls `/sdcpp/v1/capabilities` until ready, restarts with
  exponential backoff on exit, and broadcasts state transitions on PubSub:

  - `{:sd_server, :starting}`
  - `{:sd_server, :ready}`
  - `{:sd_server, :crashed, exit_status}`
  """

  use GenServer
  require Logger

  alias Studio.SdClient

  @default_topic "sd_server"
  @max_log_lines 100

  def start_link(opts \\ []) do
    name = Keyword.get(opts, :name, __MODULE__)
    GenServer.start_link(__MODULE__, opts, name: name)
  end

  @doc "PubSub topic for `sd-server` lifecycle events."
  @spec topic() :: String.t()
  def topic, do: @default_topic

  @doc "Returns true when `sd-server` is running and passed `/sdcpp/v1/capabilities`."
  @spec ready?(GenServer.server()) :: boolean()
  def ready?(server \\ __MODULE__) do
    GenServer.call(server, :ready?)
  end

  @doc "Returns current server status snapshot."
  @spec status(GenServer.server()) :: map()
  def status(server \\ __MODULE__) do
    GenServer.call(server, :status)
  end

  @doc "Builds the argv list passed to `sd-server`."
  @spec command_args(keyword()) :: [String.t()]
  def command_args(opts) do
    port = Keyword.fetch!(opts, :port)
    model_dir = Keyword.fetch!(opts, :model_dir)
    lora_dir = Keyword.get(opts, :lora_dir) || Path.join(model_dir, "loras")

    [
      "--listen-ip",
      "127.0.0.1",
      "--listen-port",
      to_string(port),
      "--model-dir",
      model_dir,
      "--lora-model-dir",
      lora_dir,
      "--offload-to-cpu",
      "--vae-tiling"
    ]
  end

  # GenServer callbacks

  @impl true
  def init(opts) do
    Process.flag(:trap_exit, true)

    autostart =
      Keyword.get_lazy(opts, :autostart, fn ->
        Application.get_env(:studio, :sd_server_autostart, false)
      end)

    model_dir =
      Keyword.get_lazy(opts, :model_dir, fn ->
        Application.get_env(:studio, :sd_model_dir, "/data/sd-models")
      end)

    lora_dir = Keyword.get(opts, :lora_dir) || Path.join(model_dir, "loras")
    port_num = Keyword.get(opts, :port, Application.get_env(:studio, :sd_server_port, 8368))

    base_url =
      Keyword.get(opts, :base_url) ||
        Application.get_env(:studio, :sd_server_url, "http://127.0.0.1:#{port_num}")

    bin =
      Keyword.get(opts, :bin) ||
        Application.get_env(:studio, :sd_server_bin, "/usr/local/bin/sd-server")

    state = %{
      autostart: autostart,
      bin: bin,
      port_num: port_num,
      model_dir: model_dir,
      lora_dir: lora_dir,
      base_url: base_url,
      sd_client_opts: Keyword.get(opts, :sd_client_opts, []),
      health_interval_ms: Keyword.get(opts, :health_interval_ms, 500),
      initial_backoff_ms: Keyword.get(opts, :initial_backoff_ms, 1_000),
      max_backoff_ms: Keyword.get(opts, :max_backoff_ms, 30_000),
      pubsub: Keyword.get(opts, :pubsub, Studio.PubSub),
      topic: Keyword.get(opts, :topic, @default_topic),
      os_port: nil,
      status: if(autostart, do: :starting, else: :disabled),
      ready: false,
      attempts: 0,
      last_exit: nil,
      line_buf: "",
      log_lines: [],
      poll_timer: nil,
      restart_timer: nil
    }

    if autostart do
      send(self(), :start_server)
    end

    {:ok, state}
  end

  @impl true
  def handle_call(:ready?, _from, state) do
    {:reply, state.ready, state}
  end

  def handle_call(:status, _from, state) do
    snapshot = %{
      status: state.status,
      ready: state.ready,
      attempts: state.attempts,
      last_exit: state.last_exit,
      base_url: state.base_url,
      logs: Enum.reverse(state.log_lines)
    }

    {:reply, snapshot, state}
  end

  @impl true
  def handle_info(:start_server, %{autostart: false} = state) do
    {:noreply, state}
  end

  def handle_info(:start_server, state) do
    state = cancel_timers(state)
    File.mkdir_p!(state.model_dir)
    File.mkdir_p!(state.lora_dir)

    cond do
      not is_binary(state.bin) or not File.exists?(state.bin) ->
        Logger.warning("sd-server binary not found at #{inspect(state.bin)}; retrying with backoff")
        broadcast(state, {:sd_server, :crashed, :enoent})
        {:noreply, schedule_restart(%{state | ready: false, status: :backoff, last_exit: :enoent})}

      true ->
        args =
          command_args(
            port: state.port_num,
            model_dir: state.model_dir,
            lora_dir: state.lora_dir
          )

        port =
          Port.open({:spawn_executable, state.bin}, [
            :binary,
            :exit_status,
            :stderr_to_stdout,
            {:args, args}
          ])

        new_state = %{
          state
          | os_port: port,
            status: :starting,
            ready: false,
            line_buf: ""
        }

        broadcast(new_state, {:sd_server, :starting})
        {:noreply, schedule_poll(new_state)}
    end
  end

  def handle_info(:poll_capabilities, %{os_port: nil} = state) do
    {:noreply, state}
  end

  def handle_info(:poll_capabilities, state) do
    opts = Keyword.merge([base_url: state.base_url, receive_timeout: 2_000, retry: false], state.sd_client_opts)

    case SdClient.capabilities(opts) do
      {:ok, _caps} ->
        new_state = %{state | ready: true, status: :ready, attempts: 0, poll_timer: nil}
        broadcast(new_state, {:sd_server, :ready})
        {:noreply, new_state}

      {:error, _reason} ->
        {:noreply, schedule_poll(state)}
    end
  end

  def handle_info({port, {:data, chunk}}, %{os_port: port} = state) do
    {lines, rest} = split_lines(state.line_buf <> chunk)
    new_logs = prepend_logs(state.log_lines, lines)
    {:noreply, %{state | line_buf: rest, log_lines: new_logs}}
  end

  def handle_info({port, {:exit_status, exit_status}}, %{os_port: port} = state) do
    Logger.warning("sd-server exited with status #{exit_status}")

    state =
      state
      |> cancel_timers()
      |> Map.merge(%{
        os_port: nil,
        ready: false,
        status: :backoff,
        last_exit: exit_status
      })

    broadcast(state, {:sd_server, :crashed, exit_status})
    {:noreply, schedule_restart(state)}
  end

  def handle_info(_msg, state), do: {:noreply, state}

  @impl true
  def terminate(_reason, state) do
    cancel_timers(state)

    if is_port(state.os_port) do
      safe_close_port(state.os_port)
    end

    :ok
  end

  # Internal helpers

  defp schedule_poll(state) do
    timer = Process.send_after(self(), :poll_capabilities, state.health_interval_ms)
    %{state | poll_timer: timer}
  end

  defp schedule_restart(state) do
    exp = min(state.attempts, 10)

    delay =
      min(
        round(state.initial_backoff_ms * :math.pow(2, exp)),
        state.max_backoff_ms
      )

    timer = Process.send_after(self(), :start_server, delay)
    %{state | restart_timer: timer, attempts: state.attempts + 1}
  end

  defp cancel_timers(state) do
    if state.poll_timer, do: Process.cancel_timer(state.poll_timer)
    if state.restart_timer, do: Process.cancel_timer(state.restart_timer)
    %{state | poll_timer: nil, restart_timer: nil}
  end

  defp broadcast(state, event) do
    Phoenix.PubSub.broadcast(state.pubsub, state.topic, event)
  end

  defp split_lines(buffer) do
    parts = String.split(buffer, "\n")
    {complete, [rest]} = Enum.split(parts, length(parts) - 1)
    {Enum.map(complete, &String.trim_trailing(&1, "\r")), rest}
  end

  defp prepend_logs(existing, []), do: existing

  defp prepend_logs(existing, new_lines) do
    new_lines
    |> Enum.reverse()
    |> Kernel.++(existing)
    |> Enum.take(@max_log_lines)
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
