defmodule Studio.MediaPathTest do
  use ExUnit.Case, async: true

  alias Studio.MediaPath

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_media_path_#{System.unique_integer([:positive])}")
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

    assert {:ok, resolved_up} = MediaPath.resolve_safe(tmp, "uploads/a.png")
    assert Path.basename(resolved_up) == "a.png"
    assert File.read!(resolved_up) == "png1"

    assert {:ok, resolved_out} = MediaPath.resolve_safe(tmp, "outputs/b.png")
    assert Path.basename(resolved_out) == "b.png"
    assert File.read!(resolved_out) == "png2"
  end

  test "resolve_safe rejects traversal, absolute paths, disallowed prefixes, bad chars, and symlink escapes", %{
    tmp: tmp,
    outside: outside,
    secret_file: secret_file
  } do
    File.write!(Path.join([tmp, "threads", "thr_1.json"]), "{}")

    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "")
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "/etc/passwd")
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "threads/thr_1.json")
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "uploads/../threads/thr_1.json")
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "uploads/./a.png")
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "uploads//a.png")
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "uploads/..\\secret.txt")
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "uploads/bad\0.png")
    assert {:error, :not_found} = MediaPath.resolve_safe(tmp, "uploads/missing.png")

    link_file = Path.join([tmp, "uploads", "escape.png"])
    File.ln_s!(secret_file, link_file)
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "uploads/escape.png")

    link_dir = Path.join([tmp, "outputs", "escape_dir"])
    File.ln_s!(outside, link_dir)
    assert {:error, :forbidden} = MediaPath.resolve_safe(tmp, "outputs/escape_dir/secret.txt")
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

    assert {:ok, _} = MediaPath.confine_to_dirs(valid_out, [outputs_dir])
    assert {:ok, _} = MediaPath.confine_to_dirs(valid_extra, [outputs_dir, extra_dir])

    assert {:error, :forbidden} = MediaPath.confine_to_dirs("outputs/ok.png", [outputs_dir])
    assert {:error, :forbidden} = MediaPath.confine_to_dirs(secret_file, [outputs_dir])
    assert {:error, :forbidden} = MediaPath.confine_to_dirs(Path.join(outputs_dir, "../threads/x.json"), [outputs_dir])
    assert {:error, :not_found} = MediaPath.confine_to_dirs(Path.join(outputs_dir, "missing.png"), [outputs_dir])

    escape_link = Path.join(outputs_dir, "escape.png")
    File.ln_s!(secret_file, escape_link)
    assert {:error, :forbidden} = MediaPath.confine_to_dirs(escape_link, [outputs_dir])

    escape_dir = Path.join(outputs_dir, "sub_escape")
    File.ln_s!(outside, escape_dir)
    assert {:error, :forbidden} = MediaPath.confine_to_dirs(Path.join(escape_dir, "secret.txt"), [outputs_dir])
  end
end
