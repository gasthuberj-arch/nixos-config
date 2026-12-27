package proxy

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"html/template"
	"io/fs"
	"net/http"
	"net/http/httputil"
	"net/url"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/gaming"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/orchestrator"
	"github.com/gasthuberj-arch/nixos-config/spaces-gateway/internal/space"
)

// ServerConfig configures host matching and UI metadata for the HTTP proxy.
type ServerConfig struct {
	Domain        string
	Subdomain     string
	ModelCacheDir string
}

// Server serves the Spaces portal UI, subdomain wake-on-request reverse proxy,
// and Unix control-socket API.
type Server struct {
	cfg    ServerConfig
	mgr    *orchestrator.Manager
	portal *template.Template
	waking *template.Template
	locked *template.Template
}

// NewServer constructs a Server.
func NewServer(cfg ServerConfig, mgr *orchestrator.Manager) *Server {
	return &Server{
		cfg:    cfg,
		mgr:    mgr,
		portal: template.Must(template.New("portal").Parse(portalHTML)),
		waking: template.Must(template.New("waking").Parse(wakingHTML)),
		locked: template.Must(template.New("locked").Parse(gamingLockedHTML)),
	}
}

func (s *Server) apexHost() string {
	return strings.ToLower(s.cfg.Subdomain + "." + s.cfg.Domain)
}

func stripPort(host string) string {
	if i := strings.LastIndexByte(host, ':'); i >= 0 && !strings.Contains(host[i:], "]") {
		return host[:i]
	}
	return host
}

// ExtractSlug parses <slug>.<subdomain>.<domain> from Host header.
func (s *Server) ExtractSlug(hostHeader string) (slug string, isApex bool) {
	host := strings.ToLower(stripPort(strings.TrimSpace(hostHeader)))
	apex := s.apexHost()
	if host == "" || host == apex || host == "127.0.0.1" || host == "localhost" {
		return "", true
	}
	suffix := "." + apex
	if strings.HasSuffix(host, suffix) {
		cand := strings.TrimSuffix(host, suffix)
		if space.ValidateSlug(cand) == nil {
			return cand, false
		}
	}
	return "", false
}

// Handler returns the main HTTP handler for Caddy reverse_proxy traffic.
func (s *Server) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
			return
		}
		slug, isApex := s.ExtractSlug(r.Host)
		if isApex {
			s.handlePortal(w, r)
			return
		}
		if slug == "" {
			http.NotFound(w, r)
			return
		}
		s.handleSpace(w, r, slug)
	})
}

// ControlHandler returns the API handler mounted on /run/spaces/control.sock.
func (s *Server) ControlHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		switch {
		case r.Method == http.MethodGet && path == "/v1/status":
			s.handleAPIStatus(w, r)
		case r.Method == http.MethodPost && path == "/v1/sleep-all-gpu":
			n := s.mgr.SleepAllGPU(r.Context(), "manual sleep-all-gpu")
			writeJSON(w, http.StatusOK, map[string]int{"stopped": n})
		case r.Method == http.MethodPost && path == "/v1/gaming/lock":
			src := r.URL.Query().Get("source")
			if src == "" {
				src = "manual"
			}
			st, stopped := s.mgr.AcquireGamingLock(r.Context(), src)
			writeJSON(w, http.StatusOK, map[string]any{"gaming": st, "stopped_gpu_spaces": stopped})
		case r.Method == http.MethodPost && path == "/v1/gaming/unlock":
			src := r.URL.Query().Get("source")
			if src == "" {
				src = "manual"
			}
			st := s.mgr.ReleaseGamingLock(src)
			writeJSON(w, http.StatusOK, map[string]any{"gaming": st})
		case strings.HasPrefix(path, "/v1/spaces/"):
			s.handleSpaceAPI(w, r, strings.TrimPrefix(path, "/v1/spaces/"))
		default:
			writeJSON(w, http.StatusNotFound, map[string]string{"error": "not found"})
		}
	})
}

func (s *Server) handlePortal(w http.ResponseWriter, r *http.Request) {
	path := r.URL.Path
	switch {
	case path == "/" && r.Method == http.MethodGet:
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_ = s.portal.Execute(w, map[string]any{
			"ApexHost": s.apexHost(),
			"CacheDir": s.cfg.ModelCacheDir,
		})
	case path == "/api/spaces" && r.Method == http.MethodGet:
		s.handleAPIStatus(w, r)
	case path == "/api/gaming/lock" && r.Method == http.MethodPost:
		st, stopped := s.mgr.AcquireGamingLock(r.Context(), "manual")
		writeJSON(w, http.StatusOK, map[string]any{"gaming": st, "stopped_gpu_spaces": stopped})
	case path == "/api/gaming/unlock" && r.Method == http.MethodPost:
		st := s.mgr.ReleaseGamingLock("manual")
		writeJSON(w, http.StatusOK, map[string]any{"gaming": st})
	case strings.HasPrefix(path, "/api/spaces/"):
		s.handleSpaceAPI(w, r, strings.TrimPrefix(path, "/api/spaces/"))
	default:
		http.NotFound(w, r)
	}
}

func (s *Server) handleAPIStatus(w http.ResponseWriter, _ *http.Request) {
	st := s.mgr.Status()
	resp := struct {
		Spaces        []orchestrator.SpaceStatus `json:"spaces"`
		GPU           gaming.GPUTelemetry        `json:"gpu"`
		Gaming        gaming.Status              `json:"gaming"`
		ApexHost      string                     `json:"apex_host"`
		CacheDir      string                     `json:"cache_dir"`
		CacheSizeMB   int64                      `json:"cache_size_mb"`
		CacheExists   bool                       `json:"cache_exists"`
	}{
		Spaces:   st.Spaces,
		GPU:      st.GPU,
		Gaming:   st.Gaming,
		ApexHost: s.apexHost(),
		CacheDir: s.cfg.ModelCacheDir,
	}
	if sizeMB, ok := dirSizeMB(s.cfg.ModelCacheDir); ok {
		resp.CacheSizeMB = sizeMB
		resp.CacheExists = true
	}
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) handleSpaceAPI(w http.ResponseWriter, r *http.Request, rest string) {
	parts := strings.Split(strings.Trim(rest, "/"), "/")
	if len(parts) != 2 {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "invalid path"})
		return
	}
	slug, action := parts[0], parts[1]
	if err := space.ValidateSlug(slug); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}

	switch {
	case action == "start" && r.Method == http.MethodPost:
		st, err := s.mgr.EnsureRunning(r.Context(), slug)
		if errors.Is(err, orchestrator.ErrSpaceNotFound) {
			writeJSON(w, http.StatusNotFound, map[string]string{"error": err.Error()})
			return
		}
		if errors.Is(err, orchestrator.ErrGamingActive) {
			writeJSON(w, http.StatusServiceUnavailable, map[string]any{"error": err.Error(), "space": st})
			return
		}
		if err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
			return
		}
		writeJSON(w, http.StatusAccepted, st)
	case action == "sleep" && r.Method == http.MethodPost:
		if err := s.mgr.Sleep(r.Context(), slug); err != nil {
			code := http.StatusInternalServerError
			if errors.Is(err, orchestrator.ErrSpaceNotFound) {
				code = http.StatusNotFound
			}
			writeJSON(w, code, map[string]string{"error": err.Error()})
			return
		}
		st, _ := s.mgr.GetSpace(slug)
		writeJSON(w, http.StatusOK, st)
	case action == "logs" && r.Method == http.MethodGet:
		tail := 200
		if q := r.URL.Query().Get("tail"); q != "" {
			if n, err := strconv.Atoi(q); err == nil && n > 0 && n <= 2000 {
				tail = n
			}
		}
		logs, err := s.mgr.Logs(r.Context(), slug, tail)
		if errors.Is(err, orchestrator.ErrSpaceNotFound) {
			writeJSON(w, http.StatusNotFound, map[string]string{"error": err.Error()})
			return
		}
		if err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
			return
		}
		writeJSON(w, http.StatusOK, map[string]string{"slug": slug, "logs": logs})
	default:
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "unsupported action"})
	}
}

func (s *Server) handleSpace(w http.ResponseWriter, r *http.Request, slug string) {
	st, err := s.mgr.EnsureRunning(r.Context(), slug)
	if errors.Is(err, orchestrator.ErrSpaceNotFound) {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.WriteHeader(http.StatusNotFound)
		_, _ = fmt.Fprintf(w, `<!doctype html><meta charset="utf-8"><title>Space Not Found</title><body style="font-family:system-ui;background:#0f1117;color:#e2e8f0;display:flex;align-items:center;justify-content:center;height:100vh;margin:0"><div style="text-align:center"><h1>Space %q not found</h1><p><a style="color:#60a5fa" href="https://%s">Back to Spaces Portal</a></p></div></body>`, slug, s.apexHost())
		return
	}
	if errors.Is(err, orchestrator.ErrGamingActive) {
		// Allow status polling from the locked page.
		if r.URL.Path == "/__spaces/status" {
			writeJSON(w, http.StatusServiceUnavailable, map[string]any{"state": "gaming_active", "space": st, "gaming": s.mgr.GamingStatus()})
			return
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Retry-After", "10")
		w.WriteHeader(http.StatusServiceUnavailable)
		_ = s.locked.Execute(w, map[string]any{
			"Space":    st,
			"Gaming":   s.mgr.GamingStatus(),
			"ApexHost": s.apexHost(),
		})
		return
	}
	if r.URL.Path == "/__spaces/status" {
		writeJSON(w, http.StatusOK, st)
		return
	}
	if st.State != orchestrator.StateRunning || st.HostPort == 0 {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Retry-After", "2")
		w.WriteHeader(http.StatusServiceUnavailable)
		_ = s.waking.Execute(w, map[string]any{
			"Space":    st,
			"ApexHost": s.apexHost(),
		})
		return
	}

	// Gradio 5.50.0 mounts <UploadProgress upload_id={undefined}> on uploads, causing a 3s stall
	// and HTTP 404 SSE error. Return an immediate SSE done event for empty/undefined upload_id.
	if r.Method == http.MethodGet && r.URL.Path == "/gradio_api/upload_progress" {
		uid := r.URL.Query().Get("upload_id")
		if uid == "" || uid == "undefined" {
			w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
			w.Header().Set("Cache-Control", "no-cache")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("data: {\"msg\":\"done\"}\n\n"))
			return
		}
	}

	target, err := url.Parse(fmt.Sprintf("http://127.0.0.1:%d", st.HostPort))
	if err != nil {
		http.Error(w, "invalid backend URL", http.StatusBadGateway)
		return
	}

	s.mgr.BeginStream(slug)
	defer s.mgr.EndStream(slug)

	rp := httputil.NewSingleHostReverseProxy(target)
	rp.FlushInterval = -1 // Flush immediately for Gradio SSE streams.
	origDirector := rp.Director
	rp.Director = func(req *http.Request) {
		origHost := req.Host
		origDirector(req)
		req.Host = origHost
		if req.Header.Get("X-Forwarded-Proto") == "" {
			req.Header.Set("X-Forwarded-Proto", "https")
		}
		req.Header.Set("X-Forwarded-Host", origHost)
	}
	rp.ErrorHandler = func(rw http.ResponseWriter, _ *http.Request, proxyErr error) {
		// If the container just died or was preempted mid-request, show friendly status.
		s.mgr.Touch(slug)
		http.Error(rw, "Space backend unavailable: "+proxyErr.Error(), http.StatusBadGateway)
	}
	rp.ServeHTTP(w, r)
}

func dirSizeMB(root string) (int64, bool) {
	if root == "" {
		return 0, false
	}
	var total int64
	err := filepath.WalkDir(root, func(_ string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if !d.IsDir() {
			if info, err := d.Info(); err == nil {
				total += info.Size()
			}
		}
		return nil
	})
	if err != nil {
		return 0, false
	}
	return total / (1024 * 1024), true
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	var buf bytes.Buffer
	_ = json.NewEncoder(&buf).Encode(v)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_, _ = w.Write(buf.Bytes())
}

// Unused helper guard avoided by calling writeJSON directly; keep StatusCode check simple.
var _ = time.Second

const portalHTML = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Homelab Spaces</title>
<style>
  :root{--bg:#0b0e14;--card:#131823;--border:#232b3d;--text:#e5e7eb;--muted:#94a3b8;--accent:#60a5fa;--ok:#22c55e;--warn:#f59e0b;--err:#ef4444;--gpu:#a78bfa}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,sans-serif;line-height:1.45}
  .wrap{max-width:1100px;margin:0 auto;padding:2rem 1.25rem}
  header{display:flex;justify-content:space-between;align-items:flex-start;gap:1rem;flex-wrap:wrap;margin-bottom:1.5rem}
  h1{margin:0;font-size:1.75rem;letter-spacing:-0.02em}
  .sub{color:var(--muted);font-size:.9rem;margin-top:.25rem}
  .banner{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1rem 1.25rem;display:flex;gap:1.5rem;align-items:center;flex-wrap:wrap;margin-bottom:1.5rem}
  .metric{display:flex;flex-direction:column;min-width:120px}
  .metric .label{font-size:.72rem;text-transform:uppercase;color:var(--muted);letter-spacing:.05em}
  .metric .val{font-weight:600;font-size:1rem}
  .spacer{flex:1}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:1rem}
  .card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1.15rem;display:flex;flex-direction:column;gap:.75rem}
  .card-top{display:flex;justify-content:space-between;align-items:flex-start;gap:.5rem}
  .title{font-weight:650;font-size:1.08rem;color:var(--text);text-decoration:none}
  .desc{color:var(--muted);font-size:.86rem;min-height:2.4em}
  .badges{display:flex;gap:.4rem;flex-wrap:wrap}
  .badge{font-size:.72rem;font-weight:600;padding:.18rem .5rem;border-radius:999px;border:1px solid var(--border);color:var(--muted);background:#0f141e}
  .badge.gpu{color:var(--gpu);border-color:#4c1d95}
  .badge.running{color:var(--ok);border-color:#14532d}
  .badge.waking,.badge.stopping{color:var(--warn);border-color:#78350f}
  .badge.preempted,.badge.error{color:var(--err);border-color:#7f1d1d}
  .actions{display:flex;gap:.5rem;margin-top:auto;padding-top:.5rem;border-top:1px solid var(--border)}
  button,a.btn{cursor:pointer;font-size:.82rem;font-weight:600;padding:.42rem .75rem;border-radius:8px;border:1px solid var(--border);background:#1b2232;color:var(--text);text-decoration:none}
  button.primary,a.btn.primary{background:#1d4ed8;border-color:#2563eb;color:#fff}
  button.danger{background:#7f1d1d;border-color:#991b1b;color:#fee2e2}
  button:hover,a.btn:hover{filter:brightness(1.12)}
  .meta{font-size:.76rem;color:var(--muted)}
  dialog{background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:12px;width:min(860px,92vw);padding:1rem}
  pre{background:#090b10;padding:.9rem;border-radius:8px;overflow:auto;max-height:60vh;font-size:.78rem;margin:.75rem 0}
  .empty{background:var(--card);border:1px dashed var(--border);border-radius:12px;padding:2rem;text-align:center;color:var(--muted)}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Homelab Spaces</h1>
      <div class="sub">Self-hosted AI demos on RX 6700 XT · auto-sleep on idle · gaming always wins</div>
    </div>
    <div id="gaming-controls"></div>
  </header>
  <section class="banner" id="gpu-banner"></section>
  <section id="spaces-root"></section>
</div>
<dialog id="logs-dialog">
  <div style="display:flex;justify-content:space-between;align-items:center">
    <strong id="logs-title">Logs</strong>
    <button onclick="document.getElementById('logs-dialog').close()">Close</button>
  </div>
  <pre id="logs-body">Loading…</pre>
</dialog>
<script>
const apex = {{.ApexHost}};
function fmtState(s){return s.charAt(0).toUpperCase()+s.slice(1)}
function esc(s){return String(s||"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
async function act(path){
  await fetch(path,{method:'POST'});
  setTimeout(refresh,250);
}
async function showLogs(slug){
  const dlg=document.getElementById('logs-dialog');
  document.getElementById('logs-title').textContent='Logs: '+slug;
  document.getElementById('logs-body').textContent='Loading…';
  dlg.showModal();
  const r=await fetch('/api/spaces/'+encodeURIComponent(slug)+'/logs?tail=200');
  const d=await r.json();
  document.getElementById('logs-body').textContent=d.logs||'(no container logs yet)';
}
async function refresh(){
  const r=await fetch('/api/spaces',{cache:'no-store'});
  const data=await r.json();
  const g=data.gpu||{};
  const gm=data.gaming||{};
  const gmEl=document.getElementById('gaming-controls');
  if(gm.active){
    gmEl.innerHTML='<button class="danger" onclick="act(\'/api/gaming/unlock\')">Unlock GPU (Gaming Active)</button>';
  }else{
    gmEl.innerHTML='<button onclick="act(\'/api/gaming/lock\')">Lock GPU for Gaming</button>';
  }
  const vram=g.available?(g.vram_used_mb+' / '+g.vram_total_mb+' MB'):'N/A';
  const pwr=g.available?(g.power_watts.toFixed(1)+' W'):'N/A';
  const busy=g.available?(g.gpu_busy_pct+'%'):'N/A';
  const gmText=gm.active?('Reserved ('+(gm.reason||'gaming')+(gm.in_cooldown?' · cooldown '+gm.cooldown_remaining_sec+'s':'')+')'):'Available';
  document.getElementById('gpu-banner').innerHTML=
    '<div class="metric"><span class="label">GPU VRAM</span><span class="val">'+esc(vram)+'</span></div>'+
    '<div class="metric"><span class="label">GPU Busy / Power</span><span class="val">'+esc(busy+' · '+pwr)+'</span></div>'+
    '<div class="metric"><span class="label">Gaming Mode</span><span class="val" style="color:'+(gm.active?'#f59e0b':'#22c55e')+'">'+esc(gmText)+'</span></div>'+
    '<div class="metric"><span class="label">HF Cache (NVMe)</span><span class="val">'+(data.cache_exists?esc((data.cache_size_mb/1024).toFixed(2)+' GB'):'empty')+'</span></div>';
  const spaces=data.spaces||[];
  const root=document.getElementById('spaces-root');
  if(!spaces.length){
    root.innerHTML='<div class="empty">No Spaces found yet.<br>Run <code>spaces init hello-rocm --template gradio-rocm &amp;&amp; spaces build hello-rocm</code> on <code>homelab</code>.</div>';
    return;
  }
  root.innerHTML='<div class="grid">'+spaces.map(sp=>{
    const url='https://'+encodeURIComponent(sp.slug)+'.'+apex;
    const gpuClass=(sp.gpu==='rocm'||sp.gpu==='vulkan')?'gpu':'';
    const meta=sp.state==='running'?('Auto-sleep in '+sp.idle_remaining_sec+'s · streams: '+sp.active_streams):(sp.message||sp.error||('Idle timeout: '+sp.idle_timeout));
    return '<div class="card">'+
      '<div class="card-top"><a class="title" href="'+url+'">'+esc(sp.title)+'</a><span class="badge '+esc(sp.state)+'">'+esc(fmtState(sp.state))+'</span></div>'+
      '<div class="desc">'+esc(sp.description||('Subdomain: '+sp.slug+'.'+apex))+'</div>'+
      '<div class="badges"><span class="badge">'+esc(sp.sdk)+'</span><span class="badge '+gpuClass+'">'+esc(sp.gpu)+'</span><span class="badge">:'+esc(sp.port)+'</span></div>'+
      '<div class="meta">'+esc(meta)+'</div>'+
      '<div class="actions">'+
        '<a class="btn primary" href="'+url+'">Open</a>'+
        (sp.state==='running'||sp.state==='waking'?'<button onclick="act(\'/api/spaces/'+encodeURIComponent(sp.slug)+'/sleep\')">Sleep</button>':'<button onclick="act(\'/api/spaces/'+encodeURIComponent(sp.slug)+'/start\')">Wake</button>')+
        '<button onclick="showLogs(\''+esc(sp.slug)+'\')">Logs</button>'+
      '</div>'+
    '</div>';
  }).join('')+'</div>';
}
refresh();
setInterval(refresh,3000);
</script>
</body>
</html>`

const wakingHTML = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Waking {{.Space.Title}}…</title>
<style>
  body{margin:0;background:#0b0e14;color:#e5e7eb;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh}
  .box{background:#131823;border:1px solid #232b3d;border-radius:16px;padding:2rem 2.5rem;text-align:center;max-width:440px}
  .spin{width:38px;height:38px;border:3px solid #232b3d;border-top-color:#60a5fa;border-radius:50%;animation:s 1s linear infinite;margin:0 auto 1rem}
  @keyframes s{to{transform:rotate(360deg)}}
  p{color:#94a3b8;font-size:.92rem}
  a{color:#60a5fa;font-size:.85rem}
</style>
</head>
<body>
<div class="box">
  <div class="spin"></div>
  <h2>Waking {{.Space.Title}}…</h2>
  <p id="msg">{{if .Space.Message}}{{.Space.Message}}{{else}}Starting container…{{end}}</p>
  <p><a href="https://{{.ApexHost}}">← Back to Spaces Portal</a></p>
</div>
<script>
async function poll(){
  try{
    const r=await fetch('/__spaces/status',{cache:'no-store'});
    const d=await r.json();
    if(d.state==='running'){location.reload();return;}
    if(d.state==='gaming_active'){location.reload();return;}
    if(d.state==='error'){document.getElementById('msg').textContent='Error: '+(d.error||'failed to start');return;}
    document.getElementById('msg').textContent=d.message||('State: '+d.state);
  }catch(e){}
  setTimeout(poll,1500);
}
setTimeout(poll,1000);
</script>
</body>
</html>`

const gamingLockedHTML = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GPU Reserved for Gaming</title>
<style>
  body{margin:0;background:#0b0e14;color:#e5e7eb;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh}
  .box{background:#131823;border:1px solid #78350f;border-radius:16px;padding:2rem 2.5rem;text-align:center;max-width:460px}
  h2{color:#f59e0b;margin-top:0}
  p{color:#94a3b8;font-size:.94rem}
  a{color:#60a5fa;font-size:.86rem}
</style>
</head>
<body>
<div class="box">
  <h2>RX 6700 XT Reserved for Gaming</h2>
  <p><strong>{{.Space.Title}}</strong> requires the host GPU and is paused so gaming keeps 100% of VRAM and clocks.</p>
  <p>Reason: <code>{{.Gaming.Reason}}</code>{{if .Gaming.InCooldown}} (cooldown: {{.Gaming.CooldownRemain}}s){{end}}</p>
  <p>This page will reload automatically once gaming finishes.</p>
  <p><a href="https://{{.ApexHost}}">← Back to Spaces Portal</a></p>
</div>
<script>setTimeout(()=>location.reload(),5000);</script>
</body>
</html>`
