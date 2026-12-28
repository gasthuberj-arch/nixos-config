defmodule StudioWeb.MediaController do
  @moduledoc """
  Safely serves files strictly confined to `<data_dir>/uploads` and `<data_dir>/outputs`.

  Rejects path traversal (`..`), absolute paths, disallowed prefixes, and symlink escapes.
  """

  use StudioWeb, :controller

  @allowed_dirs ~w(uploads outputs)

  def show(conn, %{"path" => segments}) when is_list(segments) do
    data_dir = Application.fetch_env!(:studio, :data_dir)

    case resolve_safe_path(data_dir, segments) do
      {:ok, abs_path} ->
        content_type = MIME.from_path(abs_path)

        conn
        |> put_resp_content_type(content_type)
        |> send_file(200, abs_path)

      {:error, :forbidden} ->
        conn |> put_status(403) |> text("Forbidden")

      {:error, :not_found} ->
        conn |> put_status(404) |> text("Not found")
    end
  end

  def show(conn, _params) do
    conn |> put_status(400) |> text("Bad request")
  end

  @doc "Resolves a media path segment list strictly inside `<data_dir>/{uploads,outputs}`."
  @spec resolve_safe_path(Path.t(), [String.t()]) ::
          {:ok, Path.t()} | {:error, :forbidden | :not_found}
  def resolve_safe_path(data_dir, [root | rest])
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

  def resolve_safe_path(_data_dir, _segments), do: {:error, :forbidden}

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
