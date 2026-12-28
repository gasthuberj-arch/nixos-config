defmodule StudioWeb.ControllersTest do
  use StudioWeb.ConnCase, async: false

  @tiny_png Base.decode64!(
              "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
            )

  setup do
    data_dir = Application.fetch_env!(:studio, :data_dir)
    File.mkdir_p!(Path.join(data_dir, "uploads"))
    File.mkdir_p!(Path.join(data_dir, "outputs"))

    outside = Path.join(System.tmp_dir!(), "studio_outside_#{System.unique_integer([:positive])}.txt")
    File.write!(outside, "secret")

    on_exit(fn -> File.rm(outside) end)
    %{data_dir: data_dir, outside: outside}
  end

  test "GET /healthz returns JSON status", %{conn: conn} do
    conn = get(conn, ~p"/healthz")
    body = json_response(conn, 200)

    assert body["status"] == "ok"
    assert is_boolean(body["sd_server_ready"])
    assert is_boolean(body["busy"])
  end

  test "GET /media/* serves valid upload and output files", %{conn: conn, data_dir: data_dir} do
    upload_file = Path.join([data_dir, "uploads", "sample.png"])
    output_file = Path.join([data_dir, "outputs", "gen.png"])
    File.write!(upload_file, @tiny_png)
    File.write!(output_file, @tiny_png)

    conn1 = get(conn, "/media/uploads/sample.png")
    assert response(conn1, 200) == @tiny_png
    assert get_resp_header(conn1, "content-type") |> hd() =~ "image/png"

    conn2 = get(conn, "/media/outputs/gen.png")
    assert response(conn2, 200) == @tiny_png
  end

  test "GET /media/* rejects traversal, disallowed prefixes, absolute paths, and symlink escapes", %{
    conn: conn,
    data_dir: data_dir,
    outside: outside
  } do
    assert get(conn, "/media/threads/thr_1.json").status == 403
    assert get(conn, "/media/uploads/../threads/thr_1.json").status == 403
    assert get(conn, "/media/uploads/%2e%2e/secret.txt").status == 403
    assert get(conn, "/media/uploads/missing.png").status == 404

    escape_link = Path.join([data_dir, "uploads", "escape.txt"])
    File.rm(escape_link)
    File.ln_s!(outside, escape_link)
    on_exit(fn -> File.rm(escape_link) end)

    assert get(conn, "/media/uploads/escape.txt").status == 403
    assert {:error, :forbidden} = StudioWeb.MediaController.resolve_safe_path(data_dir, ["uploads", "/etc/passwd"])

    outside_dir = Path.join(System.tmp_dir!(), "studio_outside_dir_#{System.unique_integer([:positive])}")
    File.mkdir_p!(outside_dir)
    File.write!(Path.join(outside_dir, "nested.txt"), "secret")
    sub_link = Path.join([data_dir, "uploads", "sub_escape"])
    File.rm(sub_link)
    File.ln_s!(outside_dir, sub_link)
    on_exit(fn ->
      File.rm(sub_link)
      File.rm_rf(outside_dir)
    end)

    assert get(conn, "/media/uploads/sub_escape/nested.txt").status == 403
  end

  test "does not serve /manifest.json (intercepted by Caddy)", %{conn: conn} do
    assert get(conn, "/manifest.json").status == 404
  end

  test "renders placeholder LiveView at / and /threads/:id", %{conn: conn} do
    {:ok, _view, html} = live(conn, ~p"/")
    assert html =~ "Image Edit Chat"

    {:ok, _view, html2} = live(conn, ~p"/threads/thr_demo")
    assert html2 =~ "thr_demo"
  end

  test "endpoint check_origin allows spaces.homelab.lan, localhost, and 127.0.0.1" do
    allowed = StudioWeb.Endpoint.config(:check_origin)
    assert "https://*.spaces.homelab.lan" in allowed
    assert "//127.0.0.1" in allowed
    assert "//localhost" in allowed
  end
end
