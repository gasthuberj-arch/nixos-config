defmodule Studio.AtomicFile do
  @moduledoc false

  @spec write!(Path.t(), iodata()) :: :ok
  def write!(path, content) do
    dir = Path.dirname(path)
    File.mkdir_p!(dir)
    rand = Base.url_encode64(:crypto.strong_rand_bytes(8), padding: false)
    tmp_path = Path.join(dir, ".#{Path.basename(path)}.#{rand}.tmp")

    try do
      {:ok, fd} = :file.open(tmp_path, [:write, :raw, :binary])

      try do
        :ok = :file.write(fd, content)
        :ok = :file.sync(fd)
      after
        :file.close(fd)
      end

      File.rename!(tmp_path, path)
      :ok
    rescue
      error ->
        File.rm(tmp_path)
        reraise error, __STACKTRACE__
    end
  end

  @spec write_json!(Path.t(), term()) :: :ok
  def write_json!(path, data) do
    write!(path, [Jason.encode!(data, pretty: true), "\n"])
  end
end
