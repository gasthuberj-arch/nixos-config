defmodule Studio.SdClientTest do
  use ExUnit.Case, async: true

  alias Studio.SdClient

  test "fetches capabilities, model files, and refreshes models" do
    plug = fn conn ->
      conn = Plug.Conn.fetch_query_params(conn)

      case {conn.method, conn.request_path} do
        {"GET", "/sdcpp/v1/capabilities"} ->
          Req.Test.json(conn, %{"version" => "1.0", "async" => true})

        {"GET", "/sdcpp/v1/model-files"} ->
          Req.Test.json(conn, %{"diffusion_models" => ["ideogram_4.6-Q4_K_M.gguf"]})

        {"POST", "/sdcpp/v1/models/refresh"} ->
          Req.Test.json(conn, %{"ok" => true})
      end
    end

    opts = [base_url: "http://sd.test:8368", plug: plug, retry: false]

    assert {:ok, %{"async" => true}} = SdClient.capabilities(opts)
    assert {:ok, %{"diffusion_models" => [_]}} = SdClient.model_files(opts)
    assert {:ok, %{"ok" => true}} = SdClient.refresh_models(opts)
  end

  test "submits img_gen with structured lora, ref_images, and model_args and no prompt lora tags" do
    test_pid = self()

    plug = fn conn ->
      {:ok, raw, conn} = Plug.Conn.read_body(conn)
      body = Jason.decode!(raw)
      send(test_pid, {:img_gen_body, conn.method, conn.request_path, body})
      Req.Test.json(conn, %{"job_id" => "sdjob_123", "status" => "queued"})
    end

    opts = [base_url: "http://sd.test:8368", plug: plug, retry: false]

    params = %{
      "model" => "ideogram-4-6-dev-3-step-distill-lora-q4-k-m-fast-edit-t2i",
      "prompt" => "make it blue <lora:evil:1.0> sky",
      "negative_prompt" => "blurry",
      "width" => 768,
      "height" => 768,
      "steps" => 3,
      "cfg_scale" => 1.0,
      "guidance" => 0.0,
      "sampler" => "euler",
      "seed" => 42,
      "lora" => [
        %{
          "path" => "ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors",
          "multiplier" => 1.0
        }
      ],
      "ref_images" => ["data:image/png;base64,AAAA"],
      "model_args" => "qwen_image_zero_cond_t=true"
    }

    assert {:ok, %{"job_id" => "sdjob_123"}} = SdClient.submit_img_gen(params, opts)

    assert_receive {:img_gen_body, "POST", "/sdcpp/v1/img_gen", body}
    assert body["prompt"] == "make it blue sky"
    refute String.contains?(body["prompt"], "<lora:")
    assert body["lora"] == [%{"path" => "ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors", "multiplier" => 1.0}]
    assert body["ref_images"] == ["data:image/png;base64,AAAA"]
    assert body["model_args"] == "qwen_image_zero_cond_t=true"
    assert body["sample_steps"] == 3
    assert body["sample_method"] == "euler"
  end

  test "polls job status and cancels job" do
    plug = fn conn ->
      case {conn.method, conn.request_path} do
        {"GET", "/sdcpp/v1/jobs/sdjob_1"} ->
          Req.Test.json(conn, %{"id" => "sdjob_1", "status" => "sampling", "progress" => 50})

        {"POST", "/sdcpp/v1/jobs/sdjob_1/cancel"} ->
          Req.Test.json(conn, %{"id" => "sdjob_1", "status" => "cancelled"})

        {"GET", "/sdcpp/v1/jobs/missing"} ->
          conn |> Plug.Conn.put_status(404) |> Req.Test.json(%{"error" => "not found"})
      end
    end

    opts = [base_url: "http://sd.test:8368", plug: plug, retry: false]

    assert {:ok, %{"status" => "sampling", "progress" => 50}} = SdClient.get_job("sdjob_1", opts)
    assert {:ok, %{"status" => "cancelled"}} = SdClient.cancel_job("sdjob_1", opts)
    assert {:error, {:http_error, 404, _}} = SdClient.get_job("missing", opts)
  end
end
