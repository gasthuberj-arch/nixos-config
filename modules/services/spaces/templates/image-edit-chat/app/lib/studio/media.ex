defmodule Studio.Media do
  @moduledoc """
  Deep module owning all media file confinement, upload preparation, dimension
  probing, atomic output/sidecar persistence, sidecar lookup, and deletion
  under `<data_dir>/{uploads,outputs}`.

  Isolates path-safety checks and the `scripts/image_prep.py` seam behind one
  interface so controllers, LiveViews, and background runners share a single
  implementation.
  """

  alias Studio.AtomicFile

  @allowed_dirs ~w(uploads outputs)
  @default_dimensions {768, 768}

  @doc """
  Resolves a relative media path (e.g. `"uploads/foo.png"`) strictly inside
  `<data_dir>/{uploads,outputs}`.
  """
  @spec resolve_safe(Path.t(), String.t()) ::
          {:ok, Path.t()} | {:error, :forbidden | :not_found}
  def resolve_safe(data_dir, rel_path) when is_binary(rel_path) do
    cond do
      rel_path == "" ->
        {:error, :forbidden}

      String.starts_with?(rel_path, "/") ->
        {:error, :forbidden}

      String.contains?(rel_path, "\\") or String.contains?(rel_path, "\0") ->
        {:error, :forbidden}

      true ->
        resolve_safe_segments(data_dir, String.split(rel_path, "/"))
    end
  end

  def resolve_safe(_data_dir, _rel_path), do: {:error, :forbidden}

  @doc """
  Resolves a media path segment list strictly inside `<data_dir>/{uploads,outputs}`.
  """
  @spec resolve_safe_segments(Path.t(), [String.t()]) ::
          {:ok, Path.t()} | {:error, :forbidden | :not_found}
  def resolve_safe_segments(data_dir, [root | rest])
      when root in @allowed_dirs and rest != [] do
    if Enum.any?(rest, &unsafe_segment?/1) do
      {:error, :forbidden}
    else
      allowed_root = Path.expand(Path.join(data_dir, root))
      candidate = Path.join([allowed_root | rest]) |> Path.expand()

      cond do
        not within_dir?(candidate, allowed_root) ->
          {:error, :forbidden}

        not File.exists?(candidate) ->
          {:error, :not_found}

        true ->
          case {realpath(allowed_root), realpath(candidate)} do
            {{:ok, real_root}, {:ok, real_target}} ->
              cond do
                not within_dir?(real_target, real_root) ->
                  {:error, :forbidden}

                not File.regular?(real_target) ->
                  {:error, :not_found}

                true ->
                  {:ok, real_target}
              end

            _ ->
              {:error, :not_found}
          end
      end
    end
  end

  def resolve_safe_segments(_data_dir, _segments), do: {:error, :forbidden}

  @doc """
  Confines an absolute file path strictly inside one of `allowed_dirs`,
  rejecting traversal and symlink escapes.
  """
  @spec confine_to_dirs(Path.t(), [Path.t()]) ::
          {:ok, Path.t()} | {:error, :forbidden | :not_found}
  def confine_to_dirs(path, allowed_dirs) when is_binary(path) and is_list(allowed_dirs) do
    cond do
      path == "" ->
        {:error, :forbidden}

      String.contains?(path, "\0") or String.contains?(path, "\\") ->
        {:error, :forbidden}

      Path.type(path) != :absolute ->
        {:error, :forbidden}

      true ->
        expanded_dirs = Enum.map(allowed_dirs, &Path.expand/1)
        candidate = Path.expand(path)

        cond do
          not Enum.any?(expanded_dirs, &within_dir?(candidate, &1)) ->
            {:error, :forbidden}

          not File.exists?(candidate) ->
            {:error, :not_found}

          true ->
            case realpath(candidate) do
              {:ok, real_target} ->
                real_dirs =
                  Enum.flat_map(expanded_dirs, fn dir ->
                    case realpath(dir) do
                      {:ok, real_dir} -> [real_dir]
                      _ -> []
                    end
                  end)

                cond do
                  not Enum.any?(real_dirs, &within_dir?(real_target, &1)) ->
                    {:error, :forbidden}

                  not File.regular?(real_target) ->
                    {:error, :not_found}

                  true ->
                    {:ok, real_target}
                end

              _ ->
                {:error, :not_found}
            end
        end
    end
  end

  def confine_to_dirs(_path, _allowed_dirs), do: {:error, :forbidden}

  @doc """
  Normalizes an uploaded image via `scripts/image_prep.py` into
  `<data_dir>/uploads/upload_<stamp>_<rand>.png`, removing the output on error.
  """
  @spec prepare_upload(Path.t(), Path.t(), keyword()) ::
          {:ok,
           %{
             path: String.t(),
             width: pos_integer(),
             height: pos_integer(),
             suggested_width: pos_integer(),
             suggested_height: pos_integer()
           }}
          | {:error, String.t()}
  def prepare_upload(data_dir, src_path, opts \\ []) do
    uploads_dir = Path.join(data_dir, "uploads")
    File.mkdir_p!(uploads_dir)
    stamp = DateTime.utc_now() |> Calendar.strftime("%Y%m%dT%H%M%SZ")
    rand = Base.encode16(:crypto.strong_rand_bytes(4), case: :lower)
    filename = "upload_#{stamp}_#{rand}.png"
    dst_path = Path.join(uploads_dir, filename)
    {python_bin, script_path} = image_prep_cmd(opts)

    case System.cmd(python_bin, [script_path, src_path, dst_path], stderr_to_stdout: true) do
      {output, 0} ->
        case Jason.decode(String.trim(output)) do
          {:ok, %{"width" => w, "height" => h, "suggested_width" => sw, "suggested_height" => sh}} ->
            {:ok,
             %{
               path: "uploads/#{filename}",
               width: w,
               height: h,
               suggested_width: sw,
               suggested_height: sh
             }}

          _ ->
            File.rm(dst_path)
            {:error, "Invalid response from image_prep.py"}
        end

      {output, _code} ->
        File.rm(dst_path)
        {:error, "Unsupported or invalid image: #{String.trim(output)}"}
    end
  rescue
    err ->
      {:error, "Image processing failed: #{Exception.message(err)}"}
  end

  @doc """
  Resolves `{width, height}` for a relative media path: checks the output
  `.json` sidecar first and falls back to `scripts/image_prep.py --probe`.
  Returns `{768, 768}` when the file is missing, unsafe, or unreadable.
  """
  @spec resolve_dimensions(Path.t(), String.t(), keyword()) :: {pos_integer(), pos_integer()}
  def resolve_dimensions(data_dir, rel_path, opts \\ []) do
    case resolve_safe(data_dir, rel_path) do
      {:ok, abs_path} ->
        case read_sidecar_dimensions(data_dir, rel_path) do
          {:ok, dims} -> dims
          :error -> probe_dimensions(abs_path, opts)
        end

      {:error, _} ->
        @default_dimensions
    end
  end

  @doc """
  Atomically saves generated PNG bytes and a `.json` metadata sidecar under
  `<data_dir>/outputs` using a collision-safe stem, returning the relative path.
  """
  @spec save_output(Path.t(), binary(), map(), keyword()) :: String.t()
  def save_output(data_dir, png_bytes, meta, opts \\ [])
      when is_binary(png_bytes) and is_map(meta) do
    outputs_dir = Path.join(data_dir, "outputs")
    stamp = Keyword.get_lazy(opts, :stamp, fn -> DateTime.utc_now() |> Calendar.strftime("%Y%m%dT%H%M%SZ") end)
    seed = Keyword.get(opts, :seed, Map.get(meta, "seed", 0))
    stem = unique_output_stem(outputs_dir, "#{stamp}-#{seed}")
    filename = "#{stem}.png"
    rel_path = "outputs/#{filename}"
    png_path = Path.join(outputs_dir, filename)
    json_path = Path.join(outputs_dir, "#{stem}.json")

    AtomicFile.write!(png_path, png_bytes)
    AtomicFile.write_json!(json_path, meta)
    rel_path
  end

  @doc "Reads the `.json` sidecar for a relative output media path."
  @spec read_sidecar(Path.t(), String.t()) ::
          {:ok, map()} | {:error, :forbidden | :not_found | :invalid}
  def read_sidecar(data_dir, "outputs/" <> _ = rel_path) do
    with {:ok, abs_path} <- resolve_safe(data_dir, rel_path),
         sidecar_path = Path.rootname(abs_path) <> ".json",
         {:ok, raw} <- File.read(sidecar_path),
         {:ok, decoded} when is_map(decoded) <- Jason.decode(raw) do
      {:ok, decoded}
    else
      {:error, :forbidden} -> {:error, :forbidden}
      {:error, :enoent} -> {:error, :not_found}
      {:error, :not_found} -> {:error, :not_found}
      _ -> {:error, :invalid}
    end
  end

  def read_sidecar(_data_dir, _rel_path), do: {:error, :not_found}

  @doc """
  Safely removes a media file under `<data_dir>/{uploads,outputs}` and its
  `.json` sidecar when deleting an `outputs/*.png` file.
  """
  @spec delete_media(Path.t(), String.t()) :: :ok
  def delete_media(data_dir, rel_path) when is_binary(rel_path) do
    with [prefix, name] when prefix in @allowed_dirs <- Path.split(rel_path),
         false <- unsafe_segment?(name) do
      abs = Path.join([data_dir, prefix, name])
      File.rm(abs)

      if prefix == "outputs" and String.ends_with?(name, ".png") do
        sidecar = Path.join([data_dir, prefix, Path.rootname(name) <> ".json"])
        File.rm(sidecar)
      end

      :ok
    else
      _ -> :ok
    end
  end

  def delete_media(_data_dir, _rel_path), do: :ok

  # Internal helpers

  defp read_sidecar_dimensions(data_dir, rel_path) do
    case read_sidecar(data_dir, rel_path) do
      {:ok, %{"width" => w, "height" => h}}
      when is_integer(w) and w > 0 and is_integer(h) and h > 0 ->
        {:ok, {w, h}}

      _ ->
        :error
    end
  end

  defp probe_dimensions(abs_path, opts) do
    {python_bin, script_path} = image_prep_cmd(opts)

    case System.cmd(python_bin, [script_path, "--probe", abs_path], stderr_to_stdout: true) do
      {output, 0} ->
        case Jason.decode(String.trim(output)) do
          {:ok, %{"suggested_width" => w, "suggested_height" => h}}
          when is_integer(w) and is_integer(h) and w > 0 and h > 0 ->
            {w, h}

          _ ->
            @default_dimensions
        end

      _ ->
        @default_dimensions
    end
  rescue
    _ -> @default_dimensions
  end

  defp image_prep_cmd(opts) do
    scripts_dir =
      Keyword.get(opts, :scripts_dir) ||
        Application.get_env(:studio, :scripts_dir) ||
        Path.expand("../../../scripts", __DIR__)

    python_bin =
      Keyword.get(opts, :python_bin) ||
        Application.get_env(:studio, :python_bin) ||
        System.find_executable("python3") ||
        "python3"

    script_path =
      Keyword.get(opts, :image_prep_script) ||
        Application.get_env(:studio, :image_prep_script) ||
        Path.join(scripts_dir, "image_prep.py")

    {python_bin, script_path}
  end

  defp unique_output_stem(outputs_dir, base_stem, counter \\ 1) do
    candidate = if counter == 1, do: base_stem, else: "#{base_stem}-#{counter}"
    png_path = Path.join(outputs_dir, "#{candidate}.png")
    json_path = Path.join(outputs_dir, "#{candidate}.json")

    if File.exists?(png_path) or File.exists?(json_path) do
      unique_output_stem(outputs_dir, base_stem, counter + 1)
    else
      candidate
    end
  end

  defp unsafe_segment?(seg) when is_binary(seg) do
    seg == "" or
      seg in [".", ".."] or
      String.contains?(seg, "/") or
      String.contains?(seg, "\\") or
      String.contains?(seg, "\0") or
      String.starts_with?(seg, "/")
  end

  defp unsafe_segment?(_), do: true

  defp within_dir?(path, root) do
    path == root or String.starts_with?(path, root <> "/")
  end

  defp realpath(path), do: resolve_segments(Path.split(Path.expand(path)), "", 0)

  defp resolve_segments(_parts, _acc, depth) when depth > 32, do: {:error, :eloop}
  defp resolve_segments([], acc, _depth), do: {:ok, acc}
  defp resolve_segments(["/" | rest], "", depth), do: resolve_segments(rest, "/", depth)

  defp resolve_segments([seg | rest], acc, depth) do
    next = Path.join(acc, seg)

    case File.lstat(next) do
      {:ok, %File.Stat{type: :symlink}} ->
        case :file.read_link_all(next) do
          {:ok, target_charlist} ->
            target = IO.chardata_to_string(target_charlist)

            resolved =
              if Path.type(target) == :absolute do
                target
              else
                Path.expand(target, acc)
              end

            remaining = Path.split(resolved) ++ rest
            resolve_segments(remaining, "", depth + 1)

          {:error, reason} ->
            {:error, reason}
        end

      {:ok, _stat} ->
        resolve_segments(rest, next, depth)

      {:error, reason} ->
        {:error, reason}
    end
  end
end
