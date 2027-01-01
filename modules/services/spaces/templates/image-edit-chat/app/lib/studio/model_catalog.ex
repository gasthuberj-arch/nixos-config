defmodule Studio.ModelCatalog do
  @moduledoc """
  Deep module owning model preset catalog CRUD, validation, last-used preset
  persistence, recipe path/readiness checks, LoRA/weight filename sanitization,
  and cache-status / recipe-sync delegation through the `Studio.HfBridge` seam.

  Component slot layout (`COMPONENTS`) lives exclusively in `scripts/hf_fetch.py`
  to avoid duplicating the 7-slot table in Elixir.
  """

  alias Studio.{AtomicFile, HfBridge}

  @valid_modes ~w(edit t2i both)

  @string_fields ~w(
    name mode kind
    model_repo model_file
    vae_repo vae_file
    clip_l_repo clip_l_file
    t5xxl_repo t5xxl_file
    llm_repo llm_file
    llm_vision_repo llm_vision_file
    lora_repo lora_file
    sampler extra_model_args
  )

  @default_preset_name "Ideogram 4.6 dev + 3-Step Distill LoRA (Q4_K_M, Fast Edit & T2I)"

  @builtins [
    %{
      "name" => "Ideogram 4.6 dev + 3-Step Distill LoRA (Q4_K_M, Fast Edit & T2I)",
      "mode" => "both",
      "kind" => "hf_diffusion_llm",
      "model_repo" => "leejet/Ideogram-4.6-dev-GGUF",
      "model_file" => "ideogram_4.6-Q4_K_M.gguf",
      "vae_repo" => "Comfy-Org/flux2-dev",
      "vae_file" => "split_files/vae/flux2-vae.safetensors",
      "clip_l_repo" => "",
      "clip_l_file" => "",
      "t5xxl_repo" => "",
      "t5xxl_file" => "",
      "llm_repo" => "unsloth/Qwen3-VL-8B-Instruct-GGUF",
      "llm_file" => "Qwen3-VL-8B-Instruct-Q4_K_M.gguf",
      "llm_vision_repo" => "",
      "llm_vision_file" => "",
      "lora_repo" => "lvladikov/Ideogram-4.6-dev-Distill-3steps-eDMD-LADD-LoRA",
      "lora_file" => "ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors",
      "lora_scale" => 1.0,
      "steps" => 3,
      "cfg_scale" => 1.0,
      "guidance" => 0.0,
      "sampler" => "euler",
      "extra_model_args" => ""
    },
    %{
      "name" => "Ideogram 4.6 dev (Q4_K_M, 12-Step Edit & T2I)",
      "mode" => "both",
      "kind" => "hf_diffusion_llm",
      "model_repo" => "leejet/Ideogram-4.6-dev-GGUF",
      "model_file" => "ideogram_4.6-Q4_K_M.gguf",
      "vae_repo" => "Comfy-Org/flux2-dev",
      "vae_file" => "split_files/vae/flux2-vae.safetensors",
      "clip_l_repo" => "",
      "clip_l_file" => "",
      "t5xxl_repo" => "",
      "t5xxl_file" => "",
      "llm_repo" => "unsloth/Qwen3-VL-8B-Instruct-GGUF",
      "llm_file" => "Qwen3-VL-8B-Instruct-Q4_K_M.gguf",
      "llm_vision_repo" => "",
      "llm_vision_file" => "",
      "lora_repo" => "",
      "lora_file" => "",
      "lora_scale" => 1.0,
      "steps" => 12,
      "cfg_scale" => 1.0,
      "guidance" => 0.0,
      "sampler" => "euler",
      "extra_model_args" => ""
    },
    %{
      "name" => "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)",
      "mode" => "edit",
      "kind" => "hf_diffusion_flux",
      "model_repo" => "QuantStack/FLUX.1-Kontext-dev-GGUF",
      "model_file" => "Q4_K_S",
      "vae_repo" => "ffxvs/vae-flux",
      "vae_file" => "ae.safetensors",
      "clip_l_repo" => "comfyanonymous/flux_text_encoders",
      "clip_l_file" => "clip_l.safetensors",
      "t5xxl_repo" => "city96/t5-v1_1-xxl-encoder-gguf",
      "t5xxl_file" => "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
      "llm_repo" => "",
      "llm_file" => "",
      "llm_vision_repo" => "",
      "llm_vision_file" => "",
      "lora_repo" => "",
      "lora_file" => "",
      "lora_scale" => 1.0,
      "steps" => 20,
      "cfg_scale" => 1.0,
      "guidance" => 2.5,
      "sampler" => "euler",
      "extra_model_args" => ""
    },
    %{
      "name" => "Qwen-Image-Edit-2511 (Q4_K_M, Multimodal Edit)",
      "mode" => "edit",
      "kind" => "hf_diffusion_llm",
      "model_repo" => "unsloth/Qwen-Image-Edit-2511-GGUF",
      "model_file" => "Q4_K_M",
      "vae_repo" => "Comfy-Org/Qwen-Image_ComfyUI",
      "vae_file" => "split_files/vae/qwen_image_vae.safetensors",
      "clip_l_repo" => "",
      "clip_l_file" => "",
      "t5xxl_repo" => "",
      "t5xxl_file" => "",
      "llm_repo" => "unsloth/Qwen2.5-VL-7B-Instruct-GGUF",
      "llm_file" => "Q4_K_M",
      "llm_vision_repo" => "",
      "llm_vision_file" => "",
      "lora_repo" => "",
      "lora_file" => "",
      "lora_scale" => 1.0,
      "steps" => 20,
      "cfg_scale" => 2.5,
      "guidance" => 0.0,
      "sampler" => "euler",
      "extra_model_args" => "qwen_image_zero_cond_t=true"
    },
    %{
      "name" => "Qwen-Image-Edit-2511 + MCNL NSFW LoRA (Q4_K_M, Multimodal Edit)",
      "mode" => "edit",
      "kind" => "hf_diffusion_llm",
      "model_repo" => "unsloth/Qwen-Image-Edit-2511-GGUF",
      "model_file" => "Q4_K_M",
      "vae_repo" => "Comfy-Org/Qwen-Image_ComfyUI",
      "vae_file" => "split_files/vae/qwen_image_vae.safetensors",
      "clip_l_repo" => "",
      "clip_l_file" => "",
      "t5xxl_repo" => "",
      "t5xxl_file" => "",
      "llm_repo" => "unsloth/Qwen2.5-VL-7B-Instruct-GGUF",
      "llm_file" => "Q4_K_M",
      "llm_vision_repo" => "",
      "llm_vision_file" => "",
      "lora_repo" => "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora",
      "lora_file" => "qwen-image-edit-plus-nsfw-lora.safetensors",
      "lora_scale" => 1.0,
      "steps" => 20,
      "cfg_scale" => 2.5,
      "guidance" => 0.0,
      "sampler" => "euler",
      "extra_model_args" => "qwen_image_zero_cond_t=true"
    },
    %{
      "name" => "Chroma Unlocked (Q4_K_M, Uncensored T2I)",
      "mode" => "t2i",
      "kind" => "hf_diffusion_t5",
      "model_repo" => "silveroxides/Chroma-GGUF",
      "model_file" => "q4_k_m",
      "vae_repo" => "ffxvs/vae-flux",
      "vae_file" => "ae.safetensors",
      "clip_l_repo" => "",
      "clip_l_file" => "",
      "t5xxl_repo" => "city96/t5-v1_1-xxl-encoder-gguf",
      "t5xxl_file" => "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
      "llm_repo" => "",
      "llm_file" => "",
      "llm_vision_repo" => "",
      "llm_vision_file" => "",
      "lora_repo" => "",
      "lora_file" => "",
      "lora_scale" => 1.0,
      "steps" => 24,
      "cfg_scale" => 4.0,
      "guidance" => 0.0,
      "sampler" => "euler",
      "extra_model_args" => ""
    },
    %{
      "name" => "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)",
      "mode" => "t2i",
      "kind" => "hf_diffusion_flux",
      "model_repo" => "city96/FLUX.1-schnell-gguf",
      "model_file" => "Q4_K_S",
      "vae_repo" => "ffxvs/vae-flux",
      "vae_file" => "ae.safetensors",
      "clip_l_repo" => "comfyanonymous/flux_text_encoders",
      "clip_l_file" => "clip_l.safetensors",
      "t5xxl_repo" => "city96/t5-v1_1-xxl-encoder-gguf",
      "t5xxl_file" => "t5-v1_1-xxl-encoder-Q4_K_M.gguf",
      "llm_repo" => "",
      "llm_file" => "",
      "llm_vision_repo" => "",
      "llm_vision_file" => "",
      "lora_repo" => "",
      "lora_file" => "",
      "lora_scale" => 1.0,
      "steps" => 4,
      "cfg_scale" => 1.0,
      "guidance" => 0.0,
      "sampler" => "euler",
      "extra_model_args" => ""
    }
  ]

  @builtin_names MapSet.new(Enum.map(@builtins, & &1["name"]))

  @doc "Returns the default preset name."
  @spec default_preset_name() :: String.t()
  def default_preset_name, do: @default_preset_name

  @doc "Returns the built-in preset list."
  @spec builtins() :: [map()]
  def builtins, do: @builtins

  @doc "Returns true if the name refers to a built-in preset."
  @spec builtin?(String.t()) :: boolean()
  def builtin?(name) when is_binary(name), do: MapSet.member?(@builtin_names, name)

  @doc "Returns a lowercase hyphenated slug matching `scripts/hf_fetch.py:slugify`."
  @spec slug(map() | String.t()) :: String.t()
  def slug(%{"slug" => s}) when is_binary(s) and s != "", do: slug(s)
  def slug(%{"name" => name}) when is_binary(name), do: slug(name)

  def slug(name) when is_binary(name) do
    cleaned =
      name
      |> String.downcase()
      |> String.replace(~r/[^a-z0-9]+/, "-")
      |> String.trim("-")

    if cleaned == "", do: "preset", else: cleaned
  end

  @doc "Returns a filesystem- and API-safe basename matching `scripts/hf_fetch.py:sanitize_filename`."
  @spec sanitize_filename(String.t()) :: String.t()
  def sanitize_filename(filename) when is_binary(filename) do
    filename
    |> Path.basename()
    |> String.replace(~r/[^A-Za-z0-9._-]+/, "_")
    |> String.replace(~r/^[_.]+|[_.]+$/, "")
    |> case do
      "" -> "model"
      clean -> clean
    end
  end

  @doc "Returns the sanitized LoRA basename for a preset or raw filename, or `nil` when unset."
  @spec lora_path(map() | String.t() | nil) :: String.t() | nil
  def lora_path(%{} = preset), do: lora_path(preset["lora_file"])

  def lora_path(filename) when is_binary(filename) do
    trimmed = String.trim(filename)
    if trimmed == "", do: nil, else: sanitize_filename(trimmed)
  end

  def lora_path(_), do: nil

  @doc "Returns the `sd-server` recipe JSON path for a preset or slug."
  @spec recipe_path(Path.t(), map() | String.t()) :: Path.t()
  def recipe_path(sd_model_dir, preset_or_slug) do
    Path.join([sd_model_dir, "recipes", "#{slug(preset_or_slug)}.json"])
  end

  @doc "Returns true when the `sd-server` recipe JSON exists on disk."
  @spec recipe_ready?(Path.t(), map() | String.t()) :: boolean()
  def recipe_ready?(sd_model_dir, preset_or_slug) do
    File.regular?(recipe_path(sd_model_dir, preset_or_slug))
  end

  @doc "Lists built-in presets merged with valid custom presets from `<data_dir>/presets.json`."
  @spec list(keyword()) :: [map()]
  def list(opts \\ []) do
    data_dir = data_dir(opts)
    custom = load_custom(data_dir)
    @builtins ++ custom
  end

  @doc "Fetches a preset by exact name, returning `nil` if not found."
  @spec get(String.t(), keyword()) :: map() | nil
  def get(name, opts \\ []) when is_binary(name) do
    Enum.find(list(opts), fn preset -> preset["name"] == name end)
  end

  @doc "Validates and atomically saves a custom preset to `<data_dir>/presets.json`."
  @spec save_custom(map(), keyword()) :: {:ok, map()} | {:error, String.t()}
  def save_custom(attrs, opts \\ []) when is_map(attrs) do
    data_dir = data_dir(opts)

    with {:ok, preset} <- validate(attrs) do
      if builtin?(preset["name"]) do
        {:error, "Cannot overwrite built-in preset '#{preset["name"]}'."}
      else
        existing =
          load_custom(data_dir)
          |> Enum.reject(fn item -> item["name"] == preset["name"] end)

        AtomicFile.write_json!(presets_path(data_dir), existing ++ [preset])
        {:ok, preset}
      end
    end
  end

  @doc "Returns the last-used preset name from `<data_dir>/ui_state.json`, defaulting to #1."
  @spec last_preset(keyword()) :: String.t()
  def last_preset(opts \\ []) do
    data_dir = data_dir(opts)
    path = ui_state_path(data_dir)

    with {:ok, raw} <- File.read(path),
         {:ok, %{"last_preset" => name}} when is_binary(name) <- Jason.decode(raw),
         %{} <- get(name, data_dir: data_dir) do
      name
    else
      _ -> @default_preset_name
    end
  end

  @doc "Atomically persists the last-used preset name in `<data_dir>/ui_state.json`."
  @spec put_last_preset(String.t(), keyword()) :: {:ok, String.t()} | {:error, :unknown_preset}
  def put_last_preset(name, opts \\ []) when is_binary(name) do
    data_dir = data_dir(opts)

    if get(name, data_dir: data_dir) do
      state =
        case File.read(ui_state_path(data_dir)) do
          {:ok, raw} ->
            case Jason.decode(raw) do
              {:ok, map} when is_map(map) -> map
              _ -> %{}
            end

          _ ->
            %{}
        end

      AtomicFile.write_json!(ui_state_path(data_dir), Map.put(state, "last_preset", name))
      {:ok, name}
    else
      {:error, :unknown_preset}
    end
  end

  @doc "Extracts default generation parameters from a preset map."
  @spec default_params(map()) :: map()
  def default_params(preset) when is_map(preset) do
    %{
      "steps" => preset["steps"] || 20,
      "cfg_scale" => preset["cfg_scale"] || 1.0,
      "guidance" => preset["guidance"] || 0.0,
      "sampler" => preset["sampler"] || "euler"
    }
  end

  @doc """
  Checks read-only Hugging Face cache status for `presets` via `Studio.HfBridge`.
  """
  @spec check_status([map()], keyword()) :: {:ok, map()} | {:error, term()}
  def check_status(presets, opts \\ []) when is_list(presets) do
    adapter = Keyword.get(opts, :hf_bridge) || HfBridge.default()
    bridge_opts = merge_bridge_opts(opts)
    adapter.check_status(presets, bridge_opts)
  end

  @doc """
  Non-destructively symlinks cached weights and writes `sd-server` recipes for
  `presets` (defaults to `list/1`) via `Studio.HfBridge`.
  """
  @spec sync_recipes([map()] | nil, keyword()) :: {:ok, map()} | {:error, term()}
  def sync_recipes(presets \\ nil, opts \\ []) do
    adapter = Keyword.get(opts, :hf_bridge) || HfBridge.default()
    bridge_opts = merge_bridge_opts(opts)
    data_dir = Keyword.get(bridge_opts, :data_dir) || Application.fetch_env!(:studio, :data_dir)
    resolved_presets = presets || list(data_dir: data_dir)
    adapter.sync_recipes(resolved_presets, bridge_opts)
  end

  @doc "Validates and normalizes a custom preset map."
  @spec validate(map()) :: {:ok, map()} | {:error, String.t()}
  def validate(attrs) when is_map(attrs) do
    normalized = stringify_keys(attrs)
    name = String.trim(to_string(normalized["name"] || ""))
    mode = normalized["mode"] |> to_string() |> String.trim() |> String.downcase()
    model_repo = String.trim(to_string(normalized["model_repo"] || ""))

    cond do
      name == "" ->
        {:error, "Preset name is required."}

      mode not in @valid_modes ->
        {:error, "Preset mode must be one of: edit, t2i, both."}

      model_repo == "" ->
        {:error, "model_repo is required."}

      true ->
        with {:ok, steps} <- parse_positive_int(normalized["steps"], 20, "steps"),
             {:ok, cfg_scale} <- parse_non_neg_float(normalized["cfg_scale"], 1.0, "cfg_scale"),
             {:ok, guidance} <- parse_non_neg_float(normalized["guidance"], 0.0, "guidance"),
             {:ok, lora_scale} <- parse_non_neg_float(normalized["lora_scale"], 1.0, "lora_scale") do
          base =
            Map.new(@string_fields, fn field ->
              {field, String.trim(to_string(normalized[field] || ""))}
            end)

          preset =
            base
            |> Map.merge(%{
              "name" => name,
              "mode" => mode,
              "kind" => if(base["kind"] == "", do: "custom", else: base["kind"]),
              "sampler" => if(base["sampler"] == "", do: "euler", else: base["sampler"]),
              "steps" => steps,
              "cfg_scale" => cfg_scale,
              "guidance" => guidance,
              "lora_scale" => lora_scale
            })

          {:ok, preset}
        end
    end
  end

  defp merge_bridge_opts(opts) do
    base = Keyword.get(opts, :hf_bridge_opts, [])

    extra =
      opts
      |> Keyword.drop([:hf_bridge, :hf_bridge_opts])

    Keyword.merge(base, extra)
  end

  defp load_custom(data_dir) do
    path = presets_path(data_dir)

    with {:ok, raw} <- File.read(path),
         {:ok, decoded} <- Jason.decode(raw) do
      items =
        cond do
          is_list(decoded) ->
            decoded

          is_map(decoded) ->
            Enum.map(decoded, fn
              {key, val} when is_binary(key) and is_map(val) -> Map.put_new(val, "name", key)
              _ -> nil
            end)
            |> Enum.reject(&is_nil/1)

          true ->
            []
        end

      items
      |> Enum.reduce([], fn item, acc ->
        case validate(item) do
          {:ok, preset} ->
            if builtin?(preset["name"]), do: acc, else: [preset | acc]

          {:error, _} ->
            acc
        end
      end)
      |> Enum.reverse()
    else
      _ -> []
    end
  end

  defp stringify_keys(map) do
    Map.new(map, fn {k, v} -> {to_string(k), v} end)
  end

  defp parse_positive_int(nil, default, _field), do: {:ok, default}
  defp parse_positive_int("", default, _field), do: {:ok, default}

  defp parse_positive_int(val, _default, field) when is_integer(val) do
    if val > 0, do: {:ok, val}, else: {:error, "#{field} must be a positive integer."}
  end

  defp parse_positive_int(val, _default, field) when is_binary(val) do
    case Integer.parse(String.trim(val)) do
      {n, ""} when n > 0 -> {:ok, n}
      _ -> {:error, "#{field} must be a positive integer."}
    end
  end

  defp parse_positive_int(_val, _default, field),
    do: {:error, "#{field} must be a positive integer."}

  defp parse_non_neg_float(nil, default, _field), do: {:ok, default}
  defp parse_non_neg_float("", default, _field), do: {:ok, default}

  defp parse_non_neg_float(val, _default, field) when is_number(val) do
    f = val / 1
    if f >= 0.0, do: {:ok, f}, else: {:error, "#{field} must be non-negative."}
  end

  defp parse_non_neg_float(val, _default, field) when is_binary(val) do
    case Float.parse(String.trim(val)) do
      {f, ""} when f >= 0.0 -> {:ok, f}
      _ -> {:error, "#{field} must be non-negative."}
    end
  end

  defp parse_non_neg_float(_val, _default, field),
    do: {:error, "#{field} must be non-negative."}

  defp presets_path(data_dir), do: Path.join(data_dir, "presets.json")
  defp ui_state_path(data_dir), do: Path.join(data_dir, "ui_state.json")
  defp data_dir(opts), do: Keyword.get(opts, :data_dir) || Application.fetch_env!(:studio, :data_dir)
end
