defmodule Studio.HfBridge.PythonTest do
  use ExUnit.Case, async: true

  alias Studio.HfBridge.Python

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_hf_bridge_py_#{System.unique_integer([:positive])}")
    File.mkdir_p!(tmp)
    on_exit(fn -> File.rm_rf!(tmp) end)
    %{tmp: tmp}
  end

  defp sample_preset do
    %{
      "name" => "Test Preset",
      "mode" => "both",
      "model_repo" => "org/model",
      "model_file" => "model.gguf"
    }
  end

  test "streams NDJSON over a real Port, passes HF_TOKEN via env only, and redacts output", %{
    tmp: tmp
  } do
    env_capture = Path.join(tmp, "env.txt")
    script = Path.join(tmp, "bridge_test.py")

    File.write!(script, """
    import json, os, sys
    tok = os.environ.get("HF_TOKEN", "")
    with open(#{inspect(env_capture)}, "w") as f:
        f.write(tok)
    print(f"raw leak {tok}", flush=True)
    print(json.dumps({"event": "progress", "slot": "diffusion_model", "bytes": 50, "total": 100, "rate": 1024.0}), flush=True)
    print(json.dumps({"event": "error", "message": f"boom {tok}"}), flush=True)
    print(json.dumps({"event": "done", "slug": "test-preset"}), flush=True)
    """)

    secret_tok = "hf_bridge_secret_token_9876"

    assert {:ok, handle} =
             Python.start_fetch(sample_preset(), self(),
               data_dir: tmp,
               hf_home: Path.join(tmp, "hf"),
               sd_model_dir: Path.join(tmp, "sd-models"),
               script_path: script,
               python_bin: System.find_executable("python3"),
               token: secret_tok
             )

    assert_receive {:hf_bridge, ^handle, {:line, "raw leak [REDACTED]"}}, 2000
    assert_receive {:hf_bridge, ^handle, {:event, %{"event" => "progress", "bytes" => 50}}}, 2000
    assert_receive {:hf_bridge, ^handle, {:event, %{"event" => "error", "message" => "boom [REDACTED]"}}}, 2000
    assert_receive {:hf_bridge, ^handle, {:event, %{"event" => "done", "slug" => "test-preset"}}}, 2000
    assert_receive {:hf_bridge, ^handle, {:exit, 0}}, 2000

    assert File.read!(env_capture) == secret_tok
  end

  test "cancel_fetch terminates active Port process and removes temp JSON", %{tmp: tmp} do
    script = Path.join(tmp, "slow_bridge.py")

    File.write!(script, """
    import json, time
    print(json.dumps({"event": "progress", "bytes": 1, "total": 10}), flush=True)
    time.sleep(30)
    """)

    assert {:ok, handle} =
             Python.start_fetch(sample_preset(), self(),
               data_dir: tmp,
               hf_home: Path.join(tmp, "hf"),
               sd_model_dir: Path.join(tmp, "sd-models"),
               script_path: script,
               python_bin: System.find_executable("python3")
             )

    assert_receive {:hf_bridge, ^handle, {:event, %{"event" => "progress"}}}, 2000
    assert :ok = Python.cancel_fetch(handle)
    refute Process.alive?(handle)

    tmp_files = Path.join(tmp, "tmp") |> File.ls!()
    assert tmp_files == []
  end
end
