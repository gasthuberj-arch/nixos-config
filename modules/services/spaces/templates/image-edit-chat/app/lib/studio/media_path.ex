defmodule Studio.MediaPath do
  @moduledoc """
  Path confinement helpers for media files under `<data_dir>/{uploads,outputs}`
  and explicit output directories.

  Rejects path traversal (`..`), absolute paths (for relative lookups),
  disallowed prefixes, null bytes, backslashes, and symlink escapes.
  """

  @allowed_dirs ~w(uploads outputs)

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
