defmodule StudioWeb.MediaController do
  @moduledoc """
  Safely serves files strictly confined to `<data_dir>/uploads` and `<data_dir>/outputs`.

  Rejects path traversal (`..`), absolute paths, disallowed prefixes, and symlink escapes.
  """

  use StudioWeb, :controller

  alias Studio.MediaPath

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
  def resolve_safe_path(data_dir, segments) do
    MediaPath.resolve_safe_segments(data_dir, segments)
  end
end
