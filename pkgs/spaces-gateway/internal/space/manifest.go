package space

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	DefaultPort           = 7860
	DefaultSDK            = "docker"
	DefaultGPU            = "none"
	DefaultIdleTimeout    = 15 * time.Minute
	DefaultStartupTimeout = 120 * time.Second
	DefaultHealthPath     = "/"
	DefaultMemoryLimit    = "16g"
	DefaultMemoryBytes    = int64(16) * 1024 * 1024 * 1024
	DefaultImagePrefix    = "localhost/homelab-space-"
)

var (
	slugRe   = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,38}$`)
	memRe    = regexp.MustCompile(`^([0-9]+)([bkmgBKMG])?$`)
	validSDK = map[string]bool{
		"gradio":    true,
		"streamlit": true,
		"docker":    true,
	}
	validGPU = map[string]bool{
		"none":   true,
		"rocm":   true,
		"vulkan": true,
	}
)

// Manifest defines a self-hosted Space read from <dataDir>/<slug>/space.json.
type Manifest struct {
	Slug           string            `json:"-"`
	Dir            string            `json:"-"`
	Title          string            `json:"title,omitempty"`
	Description    string            `json:"description,omitempty"`
	SDK            string            `json:"sdk,omitempty"`
	Port           int               `json:"port,omitempty"`
	GPU            string            `json:"gpu,omitempty"`
	IdleTimeout    string            `json:"idle_timeout,omitempty"`
	StartupTimeout string            `json:"startup_timeout,omitempty"`
	HealthPath     string            `json:"health_path,omitempty"`
	MemoryLimit    string            `json:"memory_limit,omitempty"`
	MountHFCache   *bool             `json:"mount_hf_cache,omitempty"`
	Image          string            `json:"image,omitempty"`
	Env            map[string]string `json:"env,omitempty"`

	// Parsed fields populated by Validate.
	IdleDuration    time.Duration `json:"-"`
	StartupDuration time.Duration `json:"-"`
	MemoryBytes     int64         `json:"-"`
	CacheMounted    bool          `json:"-"`
}

// IsLocalGPU reports whether this Space requires the host GPU.
func (m Manifest) IsLocalGPU() bool {
	return m.GPU == "rocm" || m.GPU == "vulkan"
}

// ValidateSlug verifies that slug is DNS-label safe and cannot traverse paths.
func ValidateSlug(slug string) error {
	if !slugRe.MatchString(slug) {
		return fmt.Errorf("invalid slug %q: must match %s", slug, slugRe.String())
	}
	return nil
}

// ParseMemoryLimit converts strings like "16g", "4096m", "512M", or bytes into int64 bytes.
func ParseMemoryLimit(s string) (int64, error) {
	trimmed := strings.TrimSpace(s)
	if trimmed == "" {
		return DefaultMemoryBytes, nil
	}
	match := memRe.FindStringSubmatch(trimmed)
	if match == nil {
		return 0, fmt.Errorf("invalid memory_limit %q: expected integer with optional b/k/m/g suffix", s)
	}
	val, err := strconv.ParseInt(match[1], 10, 64)
	if err != nil || val <= 0 {
		return 0, fmt.Errorf("invalid memory_limit %q: must be positive", s)
	}
	unit := strings.ToLower(match[2])
	switch unit {
	case "", "b":
		return val, nil
	case "k":
		return val * 1024, nil
	case "m":
		return val * 1024 * 1024, nil
	case "g":
		return val * 1024 * 1024 * 1024, nil
	default:
		return 0, fmt.Errorf("unsupported memory unit %q", match[2])
	}
}

// Load parses and validates a single Space manifest file.
func Load(slug, dir string, defaultIdle time.Duration) (Manifest, error) {
	if err := ValidateSlug(slug); err != nil {
		return Manifest{}, err
	}
	path := filepath.Join(dir, "space.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		return Manifest{}, fmt.Errorf("read %s: %w", path, err)
	}
	var m Manifest
	if err := json.Unmarshal(raw, &m); err != nil {
		return Manifest{}, fmt.Errorf("parse %s: %w", path, err)
	}
	m.Slug = slug
	m.Dir = dir
	if err := m.Validate(defaultIdle); err != nil {
		return Manifest{}, fmt.Errorf("validate %s: %w", path, err)
	}
	return m, nil
}

// Validate normalizes defaults and checks invariants on m.
func (m *Manifest) Validate(defaultIdle time.Duration) error {
	if err := ValidateSlug(m.Slug); err != nil {
		return err
	}
	if strings.TrimSpace(m.Title) == "" {
		m.Title = m.Slug
	}
	if m.SDK == "" {
		m.SDK = DefaultSDK
	}
	m.SDK = strings.ToLower(strings.TrimSpace(m.SDK))
	if !validSDK[m.SDK] {
		return fmt.Errorf("invalid sdk %q: must be gradio, streamlit, or docker", m.SDK)
	}
	if m.Port == 0 {
		m.Port = DefaultPort
	}
	if m.Port < 1 || m.Port > 65535 {
		return fmt.Errorf("invalid port %d: must be between 1 and 65535", m.Port)
	}
	if m.GPU == "" {
		m.GPU = DefaultGPU
	}
	m.GPU = strings.ToLower(strings.TrimSpace(m.GPU))
	if !validGPU[m.GPU] {
		return fmt.Errorf("invalid gpu %q: must be none, rocm, or vulkan", m.GPU)
	}
	if defaultIdle <= 0 {
		defaultIdle = DefaultIdleTimeout
	}
	if strings.TrimSpace(m.IdleTimeout) == "" {
		m.IdleDuration = defaultIdle
		m.IdleTimeout = defaultIdle.String()
	} else {
		d, err := time.ParseDuration(m.IdleTimeout)
		if err != nil || d <= 0 {
			return fmt.Errorf("invalid idle_timeout %q", m.IdleTimeout)
		}
		m.IdleDuration = d
	}
	if strings.TrimSpace(m.StartupTimeout) == "" {
		m.StartupDuration = DefaultStartupTimeout
		m.StartupTimeout = DefaultStartupTimeout.String()
	} else {
		d, err := time.ParseDuration(m.StartupTimeout)
		if err != nil || d <= 0 {
			return fmt.Errorf("invalid startup_timeout %q", m.StartupTimeout)
		}
		m.StartupDuration = d
	}
	if strings.TrimSpace(m.HealthPath) == "" {
		m.HealthPath = DefaultHealthPath
	} else if !strings.HasPrefix(m.HealthPath, "/") {
		return fmt.Errorf("invalid health_path %q: must start with '/'", m.HealthPath)
	}
	memBytes, err := ParseMemoryLimit(m.MemoryLimit)
	if err != nil {
		return err
	}
	m.MemoryBytes = memBytes
	if strings.TrimSpace(m.MemoryLimit) == "" {
		m.MemoryLimit = DefaultMemoryLimit
	}
	if m.MountHFCache == nil {
		m.CacheMounted = true
	} else {
		m.CacheMounted = *m.MountHFCache
	}
	if strings.TrimSpace(m.Image) == "" {
		m.Image = DefaultImagePrefix + m.Slug + ":latest"
	}
	if m.Env == nil {
		m.Env = map[string]string{}
	}
	return nil
}

// Discover scans dataDir for subdirectories containing space.json.
// Invalid or hidden entries are logged and skipped rather than failing the whole scan.
func Discover(dataDir string, defaultIdle time.Duration) ([]Manifest, error) {
	entries, err := os.ReadDir(dataDir)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return []Manifest{}, nil
		}
		return nil, fmt.Errorf("read data dir %s: %w", dataDir, err)
	}
	var out []Manifest
	for _, entry := range entries {
		name := entry.Name()
		if !entry.IsDir() || strings.HasPrefix(name, ".") || name == "hf-cache" {
			continue
		}
		dir := filepath.Join(dataDir, name)
		if _, err := os.Stat(filepath.Join(dir, "space.json")); err != nil {
			continue
		}
		m, err := Load(name, dir, defaultIdle)
		if err != nil {
			slog.Warn("skipping invalid space manifest", "slug", name, "err", err)
			continue
		}
		out = append(out, m)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Slug < out[j].Slug })
	return out, nil
}

// Frontmatter represents relevant fields extracted from a Hugging Face Space README.md.
type Frontmatter struct {
	Title         string
	SDK           string
	AppPort       int
	PythonVersion string
	AppFile       string
}

// ParseREADMEFrontmatter parses simple key: value YAML frontmatter from a Hugging Face Space README.md.
func ParseREADMEFrontmatter(path string) (Frontmatter, error) {
	f, err := os.Open(path)
	if err != nil {
		return Frontmatter{}, err
	}
	defer f.Close()

	var fm Frontmatter
	scanner := bufio.NewScanner(f)
	inBlock := false
	lineNo := 0
	for scanner.Scan() {
		lineNo++
		line := strings.TrimSpace(scanner.Text())
		if lineNo == 1 {
			if line != "---" {
				return fm, nil
			}
			inBlock = true
			continue
		}
		if !inBlock {
			break
		}
		if line == "---" {
			break
		}
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		idx := strings.IndexByte(line, ':')
		if idx <= 0 {
			continue
		}
		key := strings.TrimSpace(line[:idx])
		val := strings.TrimSpace(line[idx+1:])
		val = strings.Trim(val, `"'`)
		switch key {
		case "title":
			fm.Title = val
		case "sdk":
			fm.SDK = strings.ToLower(val)
		case "app_port":
			if p, err := strconv.Atoi(val); err == nil && p >= 1 && p <= 65535 {
				fm.AppPort = p
			}
		case "python_version":
			fm.PythonVersion = val
		case "app_file":
			fm.AppFile = val
		}
	}
	if err := scanner.Err(); err != nil {
		return fm, err
	}
	return fm, nil
}
