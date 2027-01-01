defmodule Studio.SdClient do
  @moduledoc """
  Req HTTP client for the persistent `sd-server` `/sdcpp/v1/*` API.

  All functions accept an optional keyword list including:
  - `:base_url` (defaults to `:studio, :sd_server_url`)
  - `:plug` (injectable Req/Plug handler for tests)
  - `:receive_timeout`
  - `:retry`
  """

  @lora_tag_re ~r/<lora:[^>]*>/i

  @doc "Fetches `/sdcpp/v1/capabilities`."
  @spec capabilities(keyword()) :: {:ok, map()} | {:error, term()}
  def capabilities(opts \\ []) do
    opts |> client() |> Req.get(url: "/sdcpp/v1/capabilities") |> handle_response()
  end

  @doc "Fetches `/sdcpp/v1/model-files`."
  @spec model_files(keyword()) :: {:ok, map()} | {:error, term()}
  def model_files(opts \\ []) do
    opts |> client() |> Req.get(url: "/sdcpp/v1/model-files") |> handle_response()
  end

  @doc "Calls `POST /sdcpp/v1/models/refresh`."
  @spec refresh_models(keyword()) :: {:ok, map()} | {:error, term()}
  def refresh_models(opts \\ []) do
    opts |> client() |> Req.post(url: "/sdcpp/v1/models/refresh", json: %{}) |> handle_response()
  end

  @doc """
  Submits an image generation job to `POST /sdcpp/v1/img_gen`.

  Always strips any `<lora:...>` prompt tags and sends LoRAs and `ref_images`
  through structured JSON fields only (`extra_model_args` flows through
  `scripts/hf_fetch.py` into recipe JSON `context.model_args`, not this API).
  """
  @spec submit_img_gen(map(), keyword()) :: {:ok, map()} | {:error, term()}
  def submit_img_gen(params, opts \\ []) when is_map(params) do
    payload = build_img_gen_payload(params)

    opts
    |> client()
    |> Req.post(url: "/sdcpp/v1/img_gen", json: payload)
    |> handle_response()
  end

  @doc "Polls `GET /sdcpp/v1/jobs/:id`."
  @spec get_job(String.t(), keyword()) :: {:ok, map()} | {:error, term()}
  def get_job(job_id, opts \\ []) when is_binary(job_id) do
    encoded = URI.encode_www_form(job_id)

    opts
    |> client()
    |> Req.get(url: "/sdcpp/v1/jobs/#{encoded}")
    |> handle_response()
  end

  @doc "Cancels a job via `POST /sdcpp/v1/jobs/:id/cancel`."
  @spec cancel_job(String.t(), keyword()) :: {:ok, map()} | {:error, term()}
  def cancel_job(job_id, opts \\ []) when is_binary(job_id) do
    encoded = URI.encode_www_form(job_id)

    opts
    |> client()
    |> Req.post(url: "/sdcpp/v1/jobs/#{encoded}/cancel", json: %{})
    |> handle_response()
  end

  @doc "Builds the JSON payload for `POST /sdcpp/v1/img_gen`."
  @spec build_img_gen_payload(map()) :: map()
  def build_img_gen_payload(params) when is_map(params) do
    p = Map.new(params, fn {k, v} -> {to_string(k), v} end)

    cfg_scale = p["cfg_scale"] || 1.0
    guidance_val = p["guidance"]

    guidance =
      %{"txt_cfg" => cfg_scale}
      |> then(fn g ->
        if is_number(guidance_val) and guidance_val > 0 do
          Map.put(g, "distilled_guidance", guidance_val)
        else
          g
        end
      end)

    sample_params = %{
      "sample_steps" => p["sample_steps"] || p["steps"] || 20,
      "sample_method" => p["sample_method"] || p["sampler"] || "euler",
      "guidance" => guidance
    }

    model =
      case p["model"] do
        %{} = m -> m
        val -> case blank_to_nil(val) do
                 nil -> nil
                 recipe_id -> %{"recipe" => recipe_id}
               end
      end

    lora =
      case non_empty_list(p["lora"]) do
        nil ->
          nil

        list ->
          Enum.map(list, fn
            %{} = item ->
              m = Map.new(item, fn {k, v} -> {to_string(k), v} end)
              mult = m["multiplier"] || m["scale"] || 1.0
              %{"path" => m["path"], "multiplier" => mult}

            other ->
              other
          end)
      end

    base = %{
      "prompt" => sanitize_prompt(p["prompt"] || ""),
      "negative_prompt" => sanitize_prompt(p["negative_prompt"] || ""),
      "width" => p["width"] || 768,
      "height" => p["height"] || 768,
      "seed" => p["seed"] || -1,
      "output_format" => p["output_format"] || "png",
      "sample_params" => sample_params
    }

    base
    |> maybe_put("model", model)
    |> maybe_put("lora", lora)
    |> maybe_put("ref_images", non_empty_list(p["ref_images"]))
  end

  @doc "Removes `<lora:...>` tags from prompt text and normalizes whitespace."
  @spec sanitize_prompt(String.t()) :: String.t()
  def sanitize_prompt(text) do
    text
    |> to_string()
    |> String.replace(@lora_tag_re, "")
    |> String.replace(~r/[ \t]{2,}/, " ")
    |> String.trim()
  end

  defp client(opts) do
    base_url = Keyword.get(opts, :base_url) || Application.fetch_env!(:studio, :sd_server_url)
    timeout = Keyword.get(opts, :receive_timeout, 30_000)
    retry = Keyword.get(opts, :retry, false)

    req_opts =
      [base_url: base_url, receive_timeout: timeout, retry: retry]
      |> maybe_put_kw(:plug, Keyword.get(opts, :plug))

    Req.new(req_opts)
  end

  defp handle_response({:ok, %Req.Response{status: status, body: body}}) when status in 200..299 do
    {:ok, normalize_body(body)}
  end

  defp handle_response({:ok, %Req.Response{status: status, body: body}}) do
    {:error, {:http_error, status, body}}
  end

  defp handle_response({:error, reason}), do: {:error, reason}

  defp normalize_body(body) when is_map(body), do: body

  defp normalize_body(body) when is_binary(body) do
    case Jason.decode(body) do
      {:ok, decoded} when is_map(decoded) -> decoded
      _ -> %{"raw" => body}
    end
  end

  defp normalize_body(body), do: %{"raw" => body}

  defp maybe_put(map, _key, nil), do: map
  defp maybe_put(map, key, val), do: Map.put(map, key, val)

  defp maybe_put_kw(kw, _key, nil), do: kw
  defp maybe_put_kw(kw, key, val), do: Keyword.put(kw, key, val)

  defp blank_to_nil(nil), do: nil

  defp blank_to_nil(val) when is_binary(val) do
    trimmed = String.trim(val)
    if trimmed == "", do: nil, else: trimmed
  end

  defp blank_to_nil(val), do: val

  defp non_empty_list(list) when is_list(list) and list != [], do: list
  defp non_empty_list(_), do: nil
end
