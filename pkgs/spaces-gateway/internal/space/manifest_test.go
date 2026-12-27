package space

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestValidateSlug(t *testing.T) {
	valid := []string{"a", "hello-rocm", "sdxl-123", "my-space-01"}
	for _, s := range valid {
		if err := ValidateSlug(s); err != nil {
			t.Errorf("expected slug %q valid, got error: %v", s, err)
		}
	}
	invalid := []string{"", "-bad", "Upper", "../escape", "foo/bar", "a_b", "a.b", "0123456789012345678901234567890123456789"}
	for _, s := range invalid {
		if err := ValidateSlug(s); err == nil {
			t.Errorf("expected slug %q invalid, got nil", s)
		}
	}
}

func TestParseMemoryLimit(t *testing.T) {
	cases := []struct {
		in   string
		want int64
	}{
		{"", DefaultMemoryBytes},
		{"16g", 16 * 1024 * 1024 * 1024},
		{"4096M", 4096 * 1024 * 1024},
		{"512k", 512 * 1024},
		{"1024", 1024},
	}
	for _, tc := range cases {
		got, err := ParseMemoryLimit(tc.in)
		if err != nil {
			t.Fatalf("ParseMemoryLimit(%q) unexpected error: %v", tc.in, err)
		}
		if got != tc.want {
			t.Errorf("ParseMemoryLimit(%q) = %d, want %d", tc.in, got, tc.want)
		}
	}
	for _, bad := range []string{"0g", "-4g", "16tb", "abc"} {
		if _, err := ParseMemoryLimit(bad); err == nil {
			t.Errorf("expected error for %q, got nil", bad)
		}
	}
}

func TestDiscoverAndDefaults(t *testing.T) {
	tmp := t.TempDir()

	write := func(rel, content string) {
		t.Helper()
		full := filepath.Join(tmp, rel)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(full, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}

	write("zeta/space.json", `{"title":"Zeta GPU","sdk":"gradio","gpu":"rocm","mount_hf_cache":false}`)
	write("alpha/space.json", `{"sdk":"streamlit","idle_timeout":"5m","memory_limit":"4g","env":{"FOO":"bar"}}`)
	write("invalid-gpu/space.json", `{"gpu":"cuda"}`)
	write("BAD_SLUG/space.json", `{"sdk":"docker"}`)
	write(".hidden/space.json", `{"sdk":"docker"}`)
	write("hf-cache/space.json", `{"sdk":"docker"}`)
	write("no-manifest/README.md", `hello`)

	spaces, err := Discover(tmp, 15*time.Minute)
	if err != nil {
		t.Fatalf("Discover failed: %v", err)
	}
	if len(spaces) != 2 {
		t.Fatalf("got %d spaces, want 2: %+v", len(spaces), spaces)
	}
	if spaces[0].Slug != "alpha" || spaces[0].Port != 7860 || spaces[0].GPU != "none" || !spaces[0].CacheMounted {
		t.Errorf("unexpected alpha manifest: %+v", spaces[0])
	}
	if spaces[0].IdleDuration != 5*time.Minute || spaces[0].MemoryBytes != 4*1024*1024*1024 {
		t.Errorf("unexpected alpha parsed durations/mem: %+v", spaces[0])
	}
	if spaces[1].Slug != "zeta" || !spaces[1].IsLocalGPU() || spaces[1].CacheMounted {
		t.Errorf("unexpected zeta manifest: %+v", spaces[1])
	}
	if spaces[1].Image != "localhost/homelab-space-zeta:latest" {
		t.Errorf("unexpected zeta default image: %q", spaces[1].Image)
	}
}

func TestParseREADMEFrontmatter(t *testing.T) {
	tmp := t.TempDir()
	path := filepath.Join(tmp, "README.md")
	content := `---
title: "Cool Demo"
emoji: 🚀
sdk: Gradio
python_version: "3.11"
app_port: 8501
app_file: src/app.py
---

# Cool Demo
`
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	fm, err := ParseREADMEFrontmatter(path)
	if err != nil {
		t.Fatalf("ParseREADMEFrontmatter failed: %v", err)
	}
	if fm.Title != "Cool Demo" || fm.SDK != "gradio" || fm.AppPort != 8501 || fm.PythonVersion != "3.11" || fm.AppFile != "src/app.py" {
		t.Errorf("unexpected frontmatter: %+v", fm)
	}
}
