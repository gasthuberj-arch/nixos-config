defmodule Studio.MediaTest do
  use ExUnit.Case, async: true

  alias Studio.Media

  @tiny_png Base.decode64!(
              "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
            )

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_media_#{System.unique_integer([:positive])}")
    File.mkdir_p!(Path.join(tmp, "uploads"))
    File.mkdir_p!(Path.join(tmp, "outputs"))
    File.mkdir_p!(Path.join(tmp, "threads"))

    outside = Path.join(System.tmp_dir!(), "studio_mp_outside_#{System.unique_integer([:positive])}")
    File.mkdir_p!(outside)
    secret_file = Path.join(outside, "secret.txt")
    File.write!(secret_file, "top-secret")

    on_exit(fn ->
      File.rm_rf!(tmp)
      File.rm_rf!(outside)
    end)

    %{tmp: tmp, outside: outside, secret_file: secret_file}
  end

  test "resolve_safe allows regular files under uploads and outputs", %{tmp: tmp} do
    up = Path.join([tmp, "uploads", "a.png"])
    out = Path.join([tmp, "outputs", "b.png"])
    File.write!(up, "png1")
    File.write!(out, "png2")

    assert {:ok, resolved_up} = Media.resolve_safe(tmp, "uploads/a.png")
    assert Path.basename(resolved_up) == "a.png"
    assert File.read!(resolved_up) == "png1"

    assert {:ok, resolved_out} = Media.resolve_safe(tmp, "outputs/b.png")
    assert Path.basename(resolved_out) == "b.png"
    assert File.read!(resolved_out) == "png2"
  end

  test "resolve_safe rejects traversal, absolute paths, disallowed prefixes, bad chars, and symlink escapes", %{
    tmp: tmp,
    outside: outside,
    secret_file: secret_file
  } do
    File.write!(Path.join([tmp, "threads", "thr_1.json"]), "{}")

    assert {:error, :forbidden} = Media.resolve_safe(tmp, "")
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "/etc/passwd")
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "threads/thr_1.json")
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "uploads/../threads/thr_1.json")
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "uploads/./a.png")
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "uploads//a.png")
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "uploads/..\\secret.txt")
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "uploads/bad\0.png")
    assert {:error, :not_found} = Media.resolve_safe(tmp, "uploads/missing.png")

    link_file = Path.join([tmp, "uploads", "escape.png"])
    File.ln_s!(secret_file, link_file)
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "uploads/escape.png")

    link_dir = Path.join([tmp, "outputs", "escape_dir"])
    File.ln_s!(outside, link_dir)
    assert {:error, :forbidden} = Media.resolve_safe(tmp, "outputs/escape_dir/secret.txt")
  end

  test "confine_to_dirs enforces absolute paths, allowed dirs, and symlink confinement", %{
    tmp: tmp,
    outside: outside,
    secret_file: secret_file
  } do
    outputs_dir = Path.join(tmp, "outputs")
    extra_dir = Path.join(tmp, "extra_out")
    File.mkdir_p!(extra_dir)

    valid_out = Path.join(outputs_dir, "ok.png")
    valid_extra = Path.join(extra_dir, "ok2.png")
    File.write!(valid_out, "1")
    File.write!(valid_extra, "2")

    assert {:ok, _} = Media.confine_to_dirs(valid_out, [outputs_dir])
    assert {:ok, _} = Media.confine_to_dirs(valid_extra, [outputs_dir, extra_dir])

    assert {:error, :forbidden} = Media.confine_to_dirs("outputs/ok.png", [outputs_dir])
    assert {:error, :forbidden} = Media.confine_to_dirs(secret_file, [outputs_dir])

    assert {:error, :forbidden} =
             Media.confine_to_dirs(Path.join(outputs_dir, "../threads/x.json"), [outputs_dir])

    assert {:error, :not_found} =
             Media.confine_to_dirs(Path.join(outputs_dir, "missing.png"), [outputs_dir])

    escape_link = Path.join(outputs_dir, "escape.png")
    File.ln_s!(secret_file, escape_link)
    assert {:error, :forbidden} = Media.confine_to_dirs(escape_link, [outputs_dir])

    escape_dir = Path.join(outputs_dir, "sub_escape")
    File.ln_s!(outside, escape_dir)

    assert {:error, :forbidden} =
             Media.confine_to_dirs(Path.join(escape_dir, "secret.txt"), [outputs_dir])
  end

  test "save_output, read_sidecar, and delete_media handle collisions and sidecar lifecycle", %{
    tmp: tmp
  } do
    rel1 =
      Media.save_output(tmp, @tiny_png, %{"prompt" => "one", "seed" => 42},
        stamp: "20270101T000000Z"
      )

    rel2 =
      Media.save_output(tmp, @tiny_png, %{"prompt" => "two", "seed" => 42},
        stamp: "20270101T000000Z"
      )

    assert rel1 == "outputs/20270101T000000Z-42.png"
    assert rel2 == "outputs/20270101T000000Z-42-2.png"
    assert {:ok, %{"prompt" => "one", "seed" => 42}} = Media.read_sidecar(tmp, rel1)
    assert {:ok, %{"prompt" => "two", "seed" => 42}} = Media.read_sidecar(tmp, rel2)
    assert {:error, :not_found} = Media.read_sidecar(tmp, "uploads/nope.png")
    assert {:error, :forbidden} = Media.read_sidecar(tmp, "outputs/../threads/x.json")

    assert :ok = Media.delete_media(tmp, rel1)
    refute File.exists?(Path.join(tmp, rel1))
    refute File.exists?(Path.join([tmp, "outputs", "20270101T000000Z-42.json"]))
    assert File.exists?(Path.join(tmp, rel2))

    # Unsafe paths are ignored without deleting outside files
    assert :ok = Media.delete_media(tmp, "uploads/../threads/secret.json")
  end

  test "prepare_upload and resolve_dimensions use image_prep.py and prefer sidecar", %{tmp: tmp} do
    src = Path.join(tmp, "source.jpg")
    python = System.find_executable("python3")

    {_, 0} =
      System.cmd(python, [
        "-c",
        """
        from PIL import Image
        import sys
        img = Image.new("RGB", (2048, 1024), color=(10, 20, 30))
        exif = Image.Exif()
        exif[274] = 6  # rotate 90 CW -> 1024x2048 -> suggested 512x1024
        img.save(sys.argv[1], format="JPEG", exif=exif.tobytes())
        """,
        src
      ])

    assert {:ok, meta} = Media.prepare_upload(tmp, src)
    assert String.starts_with?(meta.path, "uploads/upload_")
    assert meta.width == 1024
    assert meta.height == 2048
    assert meta.suggested_width == 512
    assert meta.suggested_height == 1024
    assert File.regular?(Path.join(tmp, meta.path))

    # Fallback probe via image_prep.py --probe
    assert Media.resolve_dimensions(tmp, meta.path) == {512, 1024}

    # Output sidecar takes precedence over image pixels
    out_rel = Media.save_output(tmp, @tiny_png, %{"width" => 832, "height" => 1216, "seed" => 7})
    assert Media.resolve_dimensions(tmp, out_rel) == {832, 1216}

    # Corrupt upload returns error and leaves no dangling file
    corrupt = Path.join(tmp, "corrupt.png")
    File.write!(corrupt, "not a png")
    before_uploads = File.ls!(Path.join(tmp, "uploads")) |> Enum.sort()
    assert {:error, msg} = Media.prepare_upload(tmp, corrupt)
    assert msg =~ "Unsupported or invalid image"
    assert File.ls!(Path.join(tmp, "uploads")) |> Enum.sort() == before_uploads

    # Missing/unsafe path falls back to 768x768
    assert Media.resolve_dimensions(tmp, "uploads/missing.png") == {768, 768}
    assert Media.resolve_dimensions(tmp, "uploads/../threads/secret.json") == {768, 768}
  end
end
