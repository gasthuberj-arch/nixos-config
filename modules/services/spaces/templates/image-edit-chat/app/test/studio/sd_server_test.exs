defmodule Studio.SdServerTest do
  use ExUnit.Case, async: true

  alias Studio.SdServer

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_sd_server_#{System.unique_integer([:positive])}")
    File.mkdir_p!(tmp)
    on_exit(fn -> File.rm_rf!(tmp) end)
    %{tmp: tmp}
  end

  test "builds expected sd-server command args" do
    args =
      SdServer.command_args(
        port: 8368,
        model_dir: "/data/sd-models",
        lora_dir: "/data/sd-models/loras"
      )

    assert args == [
             "--listen-ip",
             "127.0.0.1",
             "--listen-port",
             "8368",
             "--model-dir",
             "/data/sd-models",
             "--lora-model-dir",
             "/data/sd-models/loras",
             "--offload-to-cpu",
             "--vae-tiling"
           ]
  end

  test "stays disabled when autostart is false" do
    name = :"sd_server_disabled_#{System.unique_integer([:positive])}"
    pid = start_supervised!({SdServer, name: name, autostart: false})

    assert {:trap_exit, true} = Process.info(pid, :trap_exit)
    refute SdServer.ready?(name)
    assert %{status: :disabled, ready: false} = SdServer.status(name)
  end

  test "caps exponential backoff exponent so large attempt counts never raise", %{tmp: tmp} do
    name = :"sd_server_backoff_#{System.unique_integer([:positive])}"
    topic = "sd_server_backoff_#{System.unique_integer([:positive])}"
    Phoenix.PubSub.subscribe(Studio.PubSub, topic)

    pid =
      start_supervised!(
        {SdServer,
         name: name,
         autostart: true,
         bin: Path.join(tmp, "does_not_exist"),
         model_dir: Path.join(tmp, "models"),
         initial_backoff_ms: 100,
         max_backoff_ms: 500,
         topic: topic}
      )

    assert_receive {:sd_server, :crashed, :enoent}, 1000
    :sys.replace_state(pid, fn state -> %{state | attempts: 2_000} end)

    send(pid, :start_server)
    assert_receive {:sd_server, :crashed, :enoent}, 1000
    assert Process.alive?(pid)
    assert %{attempts: 2_001, status: :backoff} = SdServer.status(name)
  end

  test "spawns executable, waits for capabilities, broadcasts ready, and restarts with backoff on crash", %{
    tmp: tmp
  } do
    script = Path.join(tmp, "fake_sd_server.sh")
    counter = Path.join(tmp, "starts.count")
    ready_marker = Path.join(tmp, "second.started")

    File.write!(script, """
    #!/usr/bin/env bash
    echo 1 >> "#{counter}"
    echo "fake sd-server started args=$*"
    if [ "$(wc -l < "#{counter}")" -eq 1 ]; then
      sleep 0.25
      exit 7
    fi
    touch "#{ready_marker}"
    sleep 5
    """)

    File.chmod!(script, 0o755)

    topic = "sd_server_test_#{System.unique_integer([:positive])}"
    Phoenix.PubSub.subscribe(Studio.PubSub, topic)

    ready_gate = :atomics.new(1, [])

    plug = fn conn ->
      case conn.request_path do
        "/sdcpp/v1/capabilities" ->
          if :atomics.get(ready_gate, 1) == 1 do
            Req.Test.json(conn, %{"ok" => true})
          else
            conn |> Plug.Conn.put_status(503) |> Req.Test.json(%{"loading" => true})
          end
      end
    end

    name = :"sd_server_live_#{System.unique_integer([:positive])}"

    start_supervised!(
      {SdServer,
       name: name,
       autostart: true,
       bin: script,
       model_dir: Path.join(tmp, "models"),
       lora_dir: Path.join(tmp, "models/loras"),
       port: 8368,
       base_url: "http://sd.test:8368",
       sd_client_opts: [plug: plug, retry: false],
       health_interval_ms: 40,
       initial_backoff_ms: 80,
       max_backoff_ms: 500,
       topic: topic}
    )

    assert_receive {:sd_server, :starting}, 1000
    refute SdServer.ready?(name)

    :atomics.put(ready_gate, 1, 1)
    assert_receive {:sd_server, :ready}, 1000
    assert SdServer.ready?(name)

    # First instance exits with status 7 -> crashed broadcast + backoff restart
    assert_receive {:sd_server, :crashed, 7}, 1500
    refute SdServer.ready?(name)

    # Second instance starts and becomes ready again
    assert_receive {:sd_server, :starting}, 1500
    assert_receive {:sd_server, :ready}, 1500
    assert SdServer.ready?(name)

    # Wait briefly for the second bash process to finish creating the marker
    Enum.reduce_while(1..40, :wait, fn _, _ ->
      if File.exists?(ready_marker) do
        {:halt, :ok}
      else
        Process.sleep(25)
        {:cont, :wait}
      end
    end)

    assert File.exists?(ready_marker)
    assert File.read!(counter) |> String.split("\n", trim: true) |> length() >= 2
  end
end
