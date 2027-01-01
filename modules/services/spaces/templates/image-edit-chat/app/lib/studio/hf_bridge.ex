defmodule Studio.HfBridge do
  @moduledoc """
  Behaviour seam isolating Elixir from the Python `scripts/hf_fetch.py` bridge.

  Callers (`Studio.ModelCatalog`, `Studio.Downloader`) depend only on this
  interface, allowing the production adapter (`Studio.HfBridge.Python`) and the
  in-memory test adapter (`Studio.HfBridge.Fake`) to be swapped per instance
  without touching disk or spawning subprocesses in `async: true` tests.

  Messages delivered to `caller` from `start_fetch/3`:
  - `{:hf_bridge, handle, {:line, line}}`
  - `{:hf_bridge, handle, {:event, map}}`
  - `{:hf_bridge, handle, {:exit, exit_status}}`
  """

  @type handle :: term()
  @type bridge_msg ::
          {:hf_bridge, handle(), {:line, String.t()} | {:event, map()} | {:exit, integer()}}

  @callback check_status(presets :: [map()], opts :: keyword()) ::
              {:ok, map()} | {:error, term()}

  @callback sync_recipes(presets :: [map()], opts :: keyword()) ::
              {:ok, map()} | {:error, term()}

  @callback start_fetch(preset :: map(), caller :: pid(), opts :: keyword()) ::
              {:ok, handle()} | {:error, term()}

  @callback cancel_fetch(handle :: handle()) :: :ok

  @doc "Returns the configured default `Studio.HfBridge` adapter module."
  @spec default() :: module()
  def default do
    Application.get_env(:studio, :hf_bridge, Studio.HfBridge.Python)
  end

  @doc "Normalizes an optional HF token, returning `nil` when blank."
  @spec normalize_token(term()) :: String.t() | nil
  def normalize_token(nil), do: nil

  def normalize_token(token) when is_binary(token) do
    trimmed = String.trim(token)
    if trimmed == "", do: nil, else: trimmed
  end

  def normalize_token(_), do: nil

  @doc "Redacts occurrences of `token` (length >= 4) from `text`."
  @spec redact(String.t(), String.t() | nil) :: String.t()
  def redact(text, token) when is_binary(token) and byte_size(token) >= 4 do
    String.replace(text, token, "[REDACTED]")
  end

  def redact(text, _token), do: text
end
