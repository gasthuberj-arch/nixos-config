defmodule Studio.ModelCatalogTest do
  use ExUnit.Case, async: true

  alias Studio.{HfBridge, ModelCatalog}

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_catalog_#{System.unique_integer([:positive])}")
    File.mkdir_p!(tmp)
    on_exit(fn -> File.rm_rf!(tmp) end)
    %{data_dir: tmp}
  end

  test "provides all 7 built-in presets with expected defaults", %{data_dir: data_dir} do
    presets = ModelCatalog.list(data_dir: data_dir)
    assert length(presets) == 7

    names = Enum.map(presets, & &1["name"])

    assert names == [
             "Ideogram 4.6 dev + 3-Step Distill LoRA (Q4_K_M, Fast Edit & T2I)",
             "Ideogram 4.6 dev (Q4_K_M, 12-Step Edit & T2I)",
             "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)",
             "Qwen-Image-Edit-2511 (Q4_K_M, Multimodal Edit)",
             "Qwen-Image-Edit-2511 + MCNL NSFW LoRA (Q4_K_M, Multimodal Edit)",
             "Chroma Unlocked (Q4_K_M, Uncensored T2I)",
             "FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)"
           ]

    default = ModelCatalog.get(ModelCatalog.default_preset_name(), data_dir: data_dir)
    assert default["mode"] == "both"
    assert default["model_repo"] == "leejet/Ideogram-4.6-dev-GGUF"
    assert default["model_file"] == "ideogram_4.6-Q4_K_M.gguf"
    assert default["vae_repo"] == "Comfy-Org/flux2-dev"
    assert default["vae_file"] == "split_files/vae/flux2-vae.safetensors"
    assert default["llm_repo"] == "unsloth/Qwen3-VL-8B-Instruct-GGUF"
    assert default["llm_file"] == "Qwen3-VL-8B-Instruct-Q4_K_M.gguf"
    assert default["lora_repo"] == "lvladikov/Ideogram-4.6-dev-Distill-3steps-eDMD-LADD-LoRA"
    assert default["lora_file"] == "ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors"
    assert default["lora_scale"] == 1.0
    assert default["steps"] == 3
    assert default["cfg_scale"] == 1.0
    assert default["guidance"] == 0.0
    assert default["sampler"] == "euler"

    qwen =
      ModelCatalog.get("Qwen-Image-Edit-2511 + MCNL NSFW LoRA (Q4_K_M, Multimodal Edit)",
        data_dir: data_dir
      )

    assert qwen["mode"] == "edit"
    assert qwen["extra_model_args"] == "qwen_image_zero_cond_t=true"
    assert qwen["lora_repo"] == "ScottzillaSystems/qwen-image-edit-plus-nsfw-lora"
    assert qwen["lora_file"] == "qwen-image-edit-plus-nsfw-lora.safetensors"
    assert qwen["cfg_scale"] == 2.5

    chroma = ModelCatalog.get("Chroma Unlocked (Q4_K_M, Uncensored T2I)", data_dir: data_dir)
    assert chroma["mode"] == "t2i"
    assert chroma["model_repo"] == "silveroxides/Chroma-GGUF"
    assert chroma["model_file"] == "q4_k_m"
    assert chroma["steps"] == 24
    assert chroma["cfg_scale"] == 4.0

    schnell = ModelCatalog.get("FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)", data_dir: data_dir)
    assert schnell["mode"] == "t2i"
    assert schnell["steps"] == 4
  end

  test "slug matches hf_fetch.py slugify rules" do
    assert ModelCatalog.slug("Ideogram 4.6 dev + 3-Step Distill LoRA (Q4_K_M, Fast Edit & T2I)") ==
             "ideogram-4-6-dev-3-step-distill-lora-q4-k-m-fast-edit-t2i"

    assert ModelCatalog.slug("___") == "preset"
  end

  test "sanitize_filename and lora_path match hf_fetch.py rules" do
    assert ModelCatalog.sanitize_filename("dir/bad:name<lora>.safetensors") ==
             "bad_name_lora_.safetensors"

    assert ModelCatalog.sanitize_filename("...") == "model"
    assert ModelCatalog.lora_path(%{"lora_file" => ""}) == nil
    assert ModelCatalog.lora_path(%{"lora_file" => "  "}) == nil

    assert ModelCatalog.lora_path(%{"lora_file" => "sub/my lora!.safetensors"}) ==
             "my_lora_.safetensors"
  end

  test "recipe_path and recipe_ready? inspect sd_model_dir/recipes/<slug>.json", %{
    data_dir: data_dir
  } do
    sd_model_dir = Path.join(data_dir, "sd-models")
    preset_name = ModelCatalog.default_preset_name()
    expected = Path.join([sd_model_dir, "recipes", "#{ModelCatalog.slug(preset_name)}.json"])

    assert ModelCatalog.recipe_path(sd_model_dir, preset_name) == expected
    refute ModelCatalog.recipe_ready?(sd_model_dir, preset_name)

    File.mkdir_p!(Path.dirname(expected))
    File.write!(expected, ~s({"schema_version":1}))
    assert ModelCatalog.recipe_ready?(sd_model_dir, preset_name)
  end

  test "check_status and sync_recipes delegate through configured HfBridge adapter", %{
    data_dir: data_dir
  } do
    preset = ModelCatalog.get(ModelCatalog.default_preset_name(), data_dir: data_dir)
    slug = ModelCatalog.slug(preset)
    test_pid = self()

    bridge_opts = [
      notify_pid: test_pid,
      check_status: fn presets, opts ->
        assert Keyword.get(opts, :token) == "tok_abc"
        {:ok, %{slug => %{slug: slug, name: hd(presets)["name"], cached: true, components: []}}}
      end,
      sync_recipes: fn presets, _opts ->
        {:ok, %{"synced" => Enum.map(presets, &ModelCatalog.slug/1), "skipped" => []}}
      end
    ]

    assert {:ok, status_map} =
             ModelCatalog.check_status([preset],
               hf_bridge: HfBridge.Fake,
               hf_bridge_opts: bridge_opts,
               data_dir: data_dir,
               token: "tok_abc"
             )

    assert status_map[slug].cached == true
    assert_receive {:fake_hf_bridge, :check_status, [^preset], _}

    assert {:ok, %{"synced" => synced, "skipped" => []}} =
             ModelCatalog.sync_recipes(nil,
               hf_bridge: HfBridge.Fake,
               hf_bridge_opts: bridge_opts,
               data_dir: data_dir
             )

    assert length(synced) == 7
    assert_receive {:fake_hf_bridge, :sync_recipes, all_presets, _}
    assert length(all_presets) == 7
  end

  test "validates and atomically merges custom presets from /data/presets.json", %{
    data_dir: data_dir
  } do
    assert {:error, _} = ModelCatalog.save_custom(%{"name" => "", "mode" => "t2i"}, data_dir: data_dir)

    assert {:error, _} =
             ModelCatalog.save_custom(%{"name" => "Bad", "mode" => "invalid", "model_repo" => "a/b"},
               data_dir: data_dir
             )

    assert {:error, _} =
             ModelCatalog.save_custom(%{"name" => "Bad", "mode" => "t2i", "model_repo" => ""},
               data_dir: data_dir
             )

    assert {:ok, saved} =
             ModelCatalog.save_custom(
               %{
                 "name" => "My Custom FLUX",
                 "mode" => "edit",
                 "model_repo" => "example/model-gguf",
                 "model_file" => "Q4_K_M",
                 "steps" => 12,
                 "cfg_scale" => 1.5,
                 "guidance" => 2.0,
                 "sampler" => "euler"
               },
               data_dir: data_dir
             )

    assert saved["name"] == "My Custom FLUX"
    assert saved["kind"] == "custom"
    assert File.exists?(Path.join(data_dir, "presets.json"))

    presets = ModelCatalog.list(data_dir: data_dir)
    assert length(presets) == 8

    assert ModelCatalog.get("My Custom FLUX", data_dir: data_dir)["model_repo"] ==
             "example/model-gguf"
  end

  test "persists last-used preset in ui_state.json and falls back to default", %{
    data_dir: data_dir
  } do
    assert ModelCatalog.last_preset(data_dir: data_dir) == ModelCatalog.default_preset_name()

    assert {:ok, "Chroma Unlocked (Q4_K_M, Uncensored T2I)"} =
             ModelCatalog.put_last_preset("Chroma Unlocked (Q4_K_M, Uncensored T2I)",
               data_dir: data_dir
             )

    assert ModelCatalog.last_preset(data_dir: data_dir) ==
             "Chroma Unlocked (Q4_K_M, Uncensored T2I)"

    assert {:error, :unknown_preset} =
             ModelCatalog.put_last_preset("No Such Preset", data_dir: data_dir)
  end

  test "rejects overriding built-in preset name", %{data_dir: data_dir} do
    assert {:error, _} =
             ModelCatalog.save_custom(
               %{
                 "name" => ModelCatalog.default_preset_name(),
                 "mode" => "both",
                 "model_repo" => "foo/bar"
               },
               data_dir: data_dir
             )
  end
end
