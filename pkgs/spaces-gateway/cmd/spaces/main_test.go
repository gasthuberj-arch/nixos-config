package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestCmdInitSubstitutesSlugAndPreservesExecutableMode(t *testing.T) {
	tmp := t.TempDir()
	templatesDir := filepath.Join(tmp, "templates")
	dataDir := filepath.Join(tmp, "spaces")
	tmplDir := filepath.Join(templatesDir, "demo-tmpl")
	if err := os.MkdirAll(tmplDir, 0o755); err != nil {
		t.Fatal(err)
	}

	if err := os.WriteFile(
		filepath.Join(tmplDir, "space.json"),
		[]byte(`{"title":"__SLUG__","sdk":"gradio","gpu":"vulkan"}`+"\n"),
		0o644,
	); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(
		filepath.Join(tmplDir, "smoke.sh"),
		[]byte("#!/usr/bin/env bash\nSLUG=\"${1:-__SLUG__}\"\necho \"$SLUG\"\n"),
		0o755,
	); err != nil {
		t.Fatal(err)
	}

	err := cmdInit([]string{
		"--templates-dir", templatesDir,
		"--data-dir", dataDir,
		"--template", "demo-tmpl",
		"my-space",
	})
	if err != nil {
		t.Fatalf("cmdInit failed: %v", err)
	}

	dst := filepath.Join(dataDir, "my-space")
	mfBytes, err := os.ReadFile(filepath.Join(dst, "space.json"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(mfBytes), `"title":"my-space"`) {
		t.Errorf("space.json did not substitute __SLUG__: %s", string(mfBytes))
	}

	smokePath := filepath.Join(dst, "smoke.sh")
	smokeBytes, err := os.ReadFile(smokePath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(smokeBytes), `SLUG="${1:-my-space}"`) {
		t.Errorf("smoke.sh did not substitute __SLUG__: %s", string(smokeBytes))
	}
	info, err := os.Stat(smokePath)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode()&0o111 == 0 {
		t.Errorf("smoke.sh lost executable bit: mode=%o", info.Mode())
	}

	dataSubdir := filepath.Join(dst, "data")
	if st, err := os.Stat(dataSubdir); err != nil || !st.IsDir() {
		t.Errorf("expected data directory at %s, err=%v", dataSubdir, err)
	}

	err = cmdInit([]string{
		"--templates-dir", templatesDir,
		"--data-dir", dataDir,
		"--template", "missing-tmpl",
		"other-space",
	})
	if err == nil {
		t.Fatal("expected error for missing template, got nil")
	}
	if !strings.Contains(err.Error(), "demo-tmpl") {
		t.Errorf("expected error to list available template demo-tmpl, got: %v", err)
	}
}
