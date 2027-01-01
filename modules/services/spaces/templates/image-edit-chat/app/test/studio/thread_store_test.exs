defmodule Studio.ThreadStoreTest do
  use ExUnit.Case, async: true

  alias Studio.ThreadStore

  setup do
    tmp = Path.join(System.tmp_dir!(), "studio_threads_#{System.unique_integer([:positive])}")
    File.mkdir_p!(Path.join(tmp, "threads"))
    File.mkdir_p!(Path.join(tmp, "uploads"))
    File.mkdir_p!(Path.join(tmp, "outputs"))

    name = :"thread_store_#{System.unique_integer([:positive])}"
    pid = start_supervised!({ThreadStore, name: name, data_dir: tmp})
    on_exit(fn -> File.rm_rf!(tmp) end)

    %{data_dir: tmp, store: name, pid: pid}
  end

  test "creates, retrieves, auto-titles, and renames threads", %{store: store} do
    {:ok, thread} = ThreadStore.create_thread(store)
    assert String.starts_with?(thread["id"], "thr_")
    assert thread["title"] == "New chat"
    assert thread["messages"] == []

    {:ok, updated} =
      ThreadStore.append_user_message(store, thread["id"], %{
        "prompt" => "Give them both a blue shirt in warm sunset lighting",
        "preset" => "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)"
      })

    assert length(updated["messages"]) == 1
    [msg] = updated["messages"]
    assert msg["role"] == "user"
    assert msg["prompt"] == "Give them both a blue shirt in warm sunset lighting"
    assert updated["title"] != "New chat"

    {:ok, renamed} = ThreadStore.rename_thread(store, thread["id"], "Blue shirt edit")
    assert renamed["title"] == "Blue shirt edit"

    {:ok, fetched} = ThreadStore.get_thread(store, thread["id"])
    assert fetched["title"] == "Blue shirt edit"
  end

  test "lists threads sorted by updated_at desc with last-image thumbnail", %{store: store} do
    {:ok, t1} = ThreadStore.create_thread(store)
    {:ok, _} = ThreadStore.append_user_message(store, t1["id"], %{"prompt" => "first"})

    {:ok, asst1} =
      ThreadStore.append_assistant_message(store, t1["id"], %{
        "reply_to" => "m1",
        "status" => "queued",
        "preset" => "p"
      })

    {:ok, _} =
      ThreadStore.update_message(store, t1["id"], asst1["id"], %{
        "status" => "done",
        "stage" => "done",
        "progress" => 100,
        "output_image" => "outputs/first.png"
      })

    Process.sleep(5)
    {:ok, t2} = ThreadStore.create_thread(store)
    {:ok, _} = ThreadStore.append_user_message(store, t2["id"], %{"prompt" => "second"})

    list = ThreadStore.list_threads(store)
    assert Enum.map(list, & &1["id"]) == [t2["id"], t1["id"]]

    t1_summary = Enum.find(list, &(&1["id"] == t1["id"]))
    assert t1_summary["thumbnail"] == "outputs/first.png"
    t2_summary = Enum.find(list, &(&1["id"] == t2["id"]))
    assert is_nil(t2_summary["thumbnail"])
  end

  test "resolves exactly one reference image according to priority rules", %{store: store} do
    {:ok, t} = ThreadStore.create_thread(store)

    # No messages -> T2I (nil)
    assert ThreadStore.resolve_reference(t, %{}) == {:none, nil}

    {:ok, t} =
      ThreadStore.append_user_message(store, t["id"], %{
        "prompt" => "make a cat",
        "input_image" => "uploads/cat.png",
        "ref_source" => "upload"
      })

    [u1] = t["messages"]
    assert u1["ref_source"] == "upload"

    {:ok, a1} =
      ThreadStore.append_assistant_message(store, t["id"], %{
        "reply_to" => u1["id"],
        "status" => "done",
        "output_image" => "outputs/cat_v1.png"
      })

    {:ok, _} =
      ThreadStore.update_message(store, t["id"], a1["id"], %{
        "status" => "done",
        "output_image" => "outputs/cat_v1.png"
      })

    {:ok, t} = ThreadStore.get_thread(store, t["id"])

    # Auto-chain latest completed output
    assert ThreadStore.resolve_reference(t, %{mode: "edit"}) ==
             {:chain, "outputs/cat_v1.png"}

    # Explicit branch overrides auto-chain
    assert ThreadStore.resolve_reference(t, %{
             mode: "both",
             branch_image: "outputs/cat_v0.png"
           }) == {:branch, "outputs/cat_v0.png"}

    # Fresh attachment overrides branch and auto-chain
    assert ThreadStore.resolve_reference(t, %{
             mode: "both",
             input_image: "uploads/new.png",
             branch_image: "outputs/cat_v0.png"
           }) == {:upload, "uploads/new.png"}

    # Explicit detach forces T2I
    assert ThreadStore.resolve_reference(t, %{
             mode: "both",
             detach: true,
             input_image: "uploads/new.png"
           }) == {:none, nil}

    # T2I-only preset forces nil even if images exist
    assert ThreadStore.resolve_reference(t, %{
             mode: "t2i",
             input_image: "uploads/new.png",
             branch_image: "outputs/cat_v0.png"
           }) == {:none, nil}

    # nil thread handles pure T2I and explicit upload/branch cleanly
    assert ThreadStore.resolve_reference(nil, %{}) == {:none, nil}
    assert ThreadStore.resolve_reference(nil, %{input_image: "uploads/x.png"}) == {:upload, "uploads/x.png"}
  end

  test "reconciles in-flight assistant messages to error on startup", %{data_dir: data_dir} do
    thread_path = Path.join([data_dir, "threads", "thr_crash.json"])

    raw = %{
      "id" => "thr_crash",
      "title" => "Crash test",
      "created_at" => "2026-12-27T00:00:00Z",
      "updated_at" => "2026-12-27T00:00:00Z",
      "messages" => [
        %{
          "id" => "msg_1",
          "role" => "assistant",
          "status" => "sampling",
          "stage" => "sampling",
          "progress" => 40,
          "error" => nil
        },
        %{
          "id" => "msg_2",
          "role" => "assistant",
          "status" => "done",
          "stage" => "done",
          "progress" => 100,
          "output_image" => "outputs/ok.png",
          "error" => nil
        },
        %{
          "id" => "msg_3",
          "role" => "assistant",
          "status" => "downloading",
          "stage" => "downloading",
          "progress" => 10,
          "error" => nil
        }
      ]
    }

    File.write!(thread_path, Jason.encode!(raw))

    name = :"thread_store_reconcile_#{System.unique_integer([:positive])}"
    start_supervised!({ThreadStore, name: name, data_dir: data_dir}, id: :reconcile_store)

    {:ok, fetched} = ThreadStore.get_thread(name, "thr_crash")
    [m1, m2, m3] = fetched["messages"]

    assert m1["status"] == "error"
    assert m1["error"] == "Interrupted by container restart"
    assert m1["finished_at"] != nil
    assert m2["status"] == "done"
    assert m3["status"] == "error"
    assert m3["error"] == "Interrupted by container restart"
  end

  test "delete_thread removes unreferenced uploads, outputs, and sidecars only", %{
    store: store,
    data_dir: data_dir
  } do
    shared_upload = Path.join([data_dir, "uploads", "shared.png"])
    only_upload = Path.join([data_dir, "uploads", "only.png"])
    only_output = Path.join([data_dir, "outputs", "only.png"])
    only_sidecar = Path.join([data_dir, "outputs", "only.json"])
    keep_output = Path.join([data_dir, "outputs", "keep.png"])

    for f <- [shared_upload, only_upload, only_output, only_sidecar, keep_output] do
      File.write!(f, "data")
    end

    {:ok, t1} = ThreadStore.create_thread(store)
    {:ok, _} = ThreadStore.append_user_message(store, t1["id"], %{"prompt" => "a", "input_image" => "uploads/shared.png"})
    {:ok, _} = ThreadStore.append_user_message(store, t1["id"], %{"prompt" => "b", "input_image" => "uploads/only.png"})
    {:ok, a1} = ThreadStore.append_assistant_message(store, t1["id"], %{"reply_to" => "u1", "status" => "done"})
    {:ok, _} = ThreadStore.update_message(store, t1["id"], a1["id"], %{"status" => "done", "output_image" => "outputs/only.png"})

    {:ok, t2} = ThreadStore.create_thread(store)
    {:ok, _} = ThreadStore.append_user_message(store, t2["id"], %{"prompt" => "c", "input_image" => "uploads/shared.png"})
    {:ok, a2} = ThreadStore.append_assistant_message(store, t2["id"], %{"reply_to" => "u2", "status" => "done"})
    {:ok, _} = ThreadStore.update_message(store, t2["id"], a2["id"], %{"status" => "done", "output_image" => "outputs/keep.png"})

    assert :ok = ThreadStore.delete_thread(store, t1["id"])
    assert {:error, :not_found} = ThreadStore.get_thread(store, t1["id"])
    refute File.exists?(only_upload)
    refute File.exists?(only_output)
    refute File.exists?(only_sidecar)
    assert File.exists?(shared_upload)
    assert File.exists?(keep_output)
  end

  test "rejects path traversal in thread ids", %{store: store} do
    assert {:error, :invalid_id} = ThreadStore.get_thread(store, "../secret")
    assert {:error, :invalid_id} = ThreadStore.delete_thread(store, "a/b")
  end
end
