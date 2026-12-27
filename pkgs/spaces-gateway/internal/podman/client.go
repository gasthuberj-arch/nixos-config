package podman

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/user"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const (
	ManagedLabel    = "homelab.spaces.managed"
	SlugLabel       = "homelab.spaces.slug"
	GPULabel        = "homelab.spaces.gpu"
	ContainerPrefix = "homelab-space-"
	baseURL         = "http://d/v4.0.0/libpod"
)

// SpaceSpec defines everything needed to launch a Space container.
type SpaceSpec struct {
	Slug            string
	Image           string
	GPU             string // "none", "rocm", "vulkan"
	HostPort        int
	ContainerPort   int
	MemoryBytes     int64
	DataDir         string // <dataDir>/<slug>/data
	ModelCacheDir   string
	MountHFCache    bool
	ROCMGfxOverride string
	Env             map[string]string
}

// ManagedContainer summarizes a container labeled homelab.spaces.managed=true.
type ManagedContainer struct {
	ID     string            `json:"Id"`
	Names  []string          `json:"Names"`
	State  string            `json:"State"`
	Labels map[string]string `json:"Labels"`
}

// Runtime abstracts container operations so the orchestrator can be unit-tested without Podman.
type Runtime interface {
	StartSpace(ctx context.Context, spec SpaceSpec) error
	StopSpace(ctx context.Context, slug string) error
	InspectState(ctx context.Context, slug string) (string, error)
	ListManaged(ctx context.Context) ([]ManagedContainer, error)
	ContainerLogs(ctx context.Context, slug string, tail int) (string, error)
}

// Client talks to Podman's Libpod v4 REST API over a Unix socket.
type Client struct {
	socketPath string
	httpClient *http.Client
}

// NewClient constructs a Podman Unix-socket client.
func NewClient(socketPath string) *Client {
	dialer := &net.Dialer{Timeout: 5 * time.Second}
	transport := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return dialer.DialContext(ctx, "unix", socketPath)
		},
	}
	return &Client{
		socketPath: socketPath,
		httpClient: &http.Client{
			Transport: transport,
			Timeout:   60 * time.Second,
		},
	}
}

// ContainerName returns the canonical Podman container name for slug.
func ContainerName(slug string) string {
	return ContainerPrefix + slug
}

type createRequest struct {
	Name            string            `json:"name"`
	Image           string            `json:"image"`
	Labels          map[string]string `json:"labels,omitempty"`
	Env             map[string]string `json:"env,omitempty"`
	PortMappings    []portMapping     `json:"portmappings,omitempty"`
	Mounts          []mountSpec       `json:"mounts,omitempty"`
	CapDrop         []string          `json:"cap_drop,omitempty"`
	NoNewPrivileges bool              `json:"no_new_privileges"`
	ResourceLimits  *resourceLimits   `json:"resource_limits,omitempty"`
	Devices         []deviceSpec      `json:"devices,omitempty"`
	Groups          []string          `json:"groups,omitempty"`
}

type portMapping struct {
	HostIP        string `json:"host_ip"`
	HostPort      uint16 `json:"host_port"`
	ContainerPort uint16 `json:"container_port"`
	Protocol      string `json:"protocol"`
	Range         uint16 `json:"range,omitempty"`
}

type mountSpec struct {
	Type        string   `json:"type"`
	Source      string   `json:"source"`
	Destination string   `json:"destination"`
	Options     []string `json:"options,omitempty"`
}

type resourceLimits struct {
	Memory *memoryLimit `json:"memory,omitempty"`
	Pids   *pidsLimit   `json:"pids,omitempty"`
}

type memoryLimit struct {
	Limit int64 `json:"limit"`
}

type pidsLimit struct {
	Limit int64 `json:"limit"`
}

type deviceSpec struct {
	Path string `json:"path"`
}

// BuildCreatePayload builds the hardened Libpod SpecGenerator payload for spec.
func BuildCreatePayload(spec SpaceSpec) createRequest {
	env := map[string]string{
		"GRADIO_SERVER_NAME":        "0.0.0.0",
		"GRADIO_SERVER_PORT":        strconv.Itoa(spec.ContainerPort),
		"STREAMLIT_SERVER_ADDRESS":  "0.0.0.0",
		"STREAMLIT_SERVER_PORT":     strconv.Itoa(spec.ContainerPort),
		"STREAMLIT_SERVER_HEADLESS": "true",
		"PYTHONUNBUFFERED":          "1",
	}
	mounts := []mountSpec{}
	if spec.DataDir != "" {
		mounts = append(mounts, mountSpec{
			Type:        "bind",
			Source:      spec.DataDir,
			Destination: "/data",
			Options:     []string{"rw"},
		})
	}
	if spec.MountHFCache && spec.ModelCacheDir != "" {
		env["HF_HOME"] = "/cache/huggingface"
		mounts = append(mounts, mountSpec{
			Type:        "bind",
			Source:      spec.ModelCacheDir,
			Destination: "/cache/huggingface",
			Options:     []string{"rw"},
		})
	}

	var devices []deviceSpec
	groups := resolveHostGroups("spaces")
	switch spec.GPU {
	case "rocm":
		devices = []deviceSpec{
			{Path: "/dev/kfd"},
			{Path: "/dev/dri"},
		}
		groups = append(groups, resolveHostGroups("video", "render")...)
		if spec.ROCMGfxOverride != "" {
			env["HSA_OVERRIDE_GFX_VERSION"] = spec.ROCMGfxOverride
		}
	case "vulkan":
		devices = []deviceSpec{
			{Path: "/dev/dri"},
		}
		groups = append(groups, resolveHostGroups("video", "render")...)
	}

	// User-supplied env vars override defaults.
	for k, v := range spec.Env {
		env[k] = v
	}

	mem := spec.MemoryBytes
	if mem <= 0 {
		mem = int64(16) * 1024 * 1024 * 1024
	}

	return createRequest{
		Name:  ContainerName(spec.Slug),
		Image: spec.Image,
		Labels: map[string]string{
			ManagedLabel: "true",
			SlugLabel:    spec.Slug,
			GPULabel:     spec.GPU,
		},
		Env: env,
		PortMappings: []portMapping{
			{
				HostIP:        "127.0.0.1",
				HostPort:      uint16(spec.HostPort),
				ContainerPort: uint16(spec.ContainerPort),
				Protocol:      "tcp",
				Range:         1,
			},
		},
		Mounts:          mounts,
		CapDrop:         []string{"ALL"},
		NoNewPrivileges: true,
		ResourceLimits: &resourceLimits{
			Memory: &memoryLimit{Limit: mem},
			Pids:   &pidsLimit{Limit: 512},
		},
		Devices: devices,
		Groups:  groups,
	}
}

// resolveHostGroups maps host group names to numeric GID strings so Podman
// does not fail when a container image lacks matching entries in /etc/group.
func resolveHostGroups(names ...string) []string {
	out := make([]string, 0, len(names))
	for _, name := range names {
		if g, err := user.LookupGroup(name); err == nil && g.Gid != "" {
			out = append(out, g.Gid)
		} else {
			out = append(out, name)
		}
	}
	return out
}

// StartSpace removes any stale container, creates a fresh hardened container, and starts it.
func (c *Client) StartSpace(ctx context.Context, spec SpaceSpec) error {
	if spec.DataDir != "" {
		if err := os.MkdirAll(filepath.Clean(spec.DataDir), 0o775); err != nil {
			return fmt.Errorf("ensure space data dir %s: %w", spec.DataDir, err)
		}
	}
	name := ContainerName(spec.Slug)
	// Ignore 404 when removing any stale container.
	if err := c.removeContainer(ctx, name, true); err != nil {
		return err
	}

	payload := BuildCreatePayload(spec)
	body, err := json.Marshal(payload)
	if err != nil {
		return fmt.Errorf("marshal create request: %w", err)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/containers/create", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("create container %s: %w", name, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusCreated && resp.StatusCode != http.StatusOK {
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return fmt.Errorf("create container %s failed (%d): %s", name, resp.StatusCode, strings.TrimSpace(string(raw)))
	}

	startReq, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/containers/"+url.PathEscape(name)+"/start", nil)
	if err != nil {
		return err
	}
	startResp, err := c.httpClient.Do(startReq)
	if err != nil {
		return fmt.Errorf("start container %s: %w", name, err)
	}
	defer startResp.Body.Close()
	if startResp.StatusCode != http.StatusNoContent && startResp.StatusCode != http.StatusOK && startResp.StatusCode != http.StatusNotModified {
		raw, _ := io.ReadAll(io.LimitReader(startResp.Body, 4096))
		return fmt.Errorf("start container %s failed (%d): %s", name, startResp.StatusCode, strings.TrimSpace(string(raw)))
	}
	return nil
}

// StopSpace gracefully stops and removes the container for slug.
func (c *Client) StopSpace(ctx context.Context, slug string) error {
	name := ContainerName(slug)
	stopReq, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/containers/"+url.PathEscape(name)+"/stop?t=10", nil)
	if err != nil {
		return err
	}
	resp, err := c.httpClient.Do(stopReq)
	if err != nil {
		return fmt.Errorf("stop container %s: %w", name, err)
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusNoContent && resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusNotModified && resp.StatusCode != http.StatusNotFound {
		return fmt.Errorf("stop container %s failed (%d)", name, resp.StatusCode)
	}
	return c.removeContainer(ctx, name, true)
}

func (c *Client) removeContainer(ctx context.Context, name string, force bool) error {
	u := fmt.Sprintf("%s/containers/%s?force=%t", baseURL, url.PathEscape(name), force)
	req, err := http.NewRequestWithContext(ctx, http.MethodDelete, u, nil)
	if err != nil {
		return err
	}
	resp, err := c.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("remove container %s: %w", name, err)
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusNoContent && resp.StatusCode != http.StatusNotFound {
		return fmt.Errorf("remove container %s failed (%d)", name, resp.StatusCode)
	}
	return nil
}

// InspectState returns the container state string ("running", "exited", etc.), or "" if absent.
func (c *Client) InspectState(ctx context.Context, slug string) (string, error) {
	name := ContainerName(slug)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/containers/"+url.PathEscape(name)+"/json", nil)
	if err != nil {
		return "", err
	}
	resp, err := c.httpClient.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return "", nil
	}
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("inspect %s failed (%d)", name, resp.StatusCode)
	}
	var out struct {
		State struct {
			Status string `json:"Status"`
		} `json:"State"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return "", err
	}
	return out.State.Status, nil
}

// ListManaged lists all containers carrying homelab.spaces.managed=true.
func (c *Client) ListManaged(ctx context.Context) ([]ManagedContainer, error) {
	filters := `{"label":["` + ManagedLabel + `=true"]}`
	u := baseURL + "/containers/json?all=true&filters=" + url.QueryEscape(filters)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return nil, err
	}
	resp, err := c.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("list managed containers: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		return nil, fmt.Errorf("list managed containers failed (%d): %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	var list []ManagedContainer
	if err := json.NewDecoder(resp.Body).Decode(&list); err != nil {
		return nil, err
	}
	return list, nil
}

// ContainerLogs returns the last tail lines of stdout+stderr from the container.
func (c *Client) ContainerLogs(ctx context.Context, slug string, tail int) (string, error) {
	if tail <= 0 {
		tail = 200
	}
	name := ContainerName(slug)
	u := fmt.Sprintf("%s/containers/%s/logs?stdout=true&stderr=true&tail=%d", baseURL, url.PathEscape(name), tail)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return "", err
	}
	resp, err := c.httpClient.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return "", nil
	}
	if resp.StatusCode != http.StatusOK {
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 2048))
		return "", fmt.Errorf("logs for %s failed (%d): %s", name, resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return "", err
	}
	return demuxLogs(raw), nil
}

// demuxLogs strips Docker/Podman 8-byte multiplexed stream headers if present.
func demuxLogs(raw []byte) string {
	if len(raw) < 8 {
		return string(raw)
	}
	var out bytes.Buffer
	pos := 0
	for pos+8 <= len(raw) {
		stream := raw[pos]
		if (stream != 1 && stream != 2) || raw[pos+1] != 0 || raw[pos+2] != 0 || raw[pos+3] != 0 {
			// Not a multiplexed stream; return raw text.
			if pos == 0 {
				return string(raw)
			}
			out.Write(raw[pos:])
			break
		}
		size := int(binary.BigEndian.Uint32(raw[pos+4 : pos+8]))
		pos += 8
		if size < 0 || pos+size > len(raw) {
			return string(raw)
		}
		out.Write(raw[pos : pos+size])
		pos += size
	}
	return out.String()
}
