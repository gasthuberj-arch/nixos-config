# Plan: Gemini-Style Image Edit Chat (Phoenix LiveView + Persistent `sd-server`)

**Status:** Approved. Tracked as GitHub issues (see §8). Orb dispatch is held (`ready-for-agent` not applied) until LLM usage is available.
**Target host:** `homelab` (RX 6700 XT 12 GB VRAM, Vulkan, Tailscale + Caddy + Authelia SSO)
**New Space template:** `modules/services/spaces/templates/image-edit-chat/`
**Side-by-side Space slug:** `image-edit-chat` (`https://image-edit-chat.spaces.homelab.lan`)
**Supersedes:** `docs/plans/image-edit-livebook-sd-server.md`

---

## 1. Overview & UX Vision

The current `image-edit-studio` Space (`modules/services/spaces/templates/image-edit-studio/`) runs Gradio driving one-shot `sd-cli` subprocesses. In daily phone use, two things hurt:

1. **Jobs die on disconnect:** When a phone locks, switches apps, or drops a packet, Gradio tears down the SSE generator and `_stream_subprocess` immediately `SIGTERM`s `sd-cli`, discarding the run.
2. **Cold-start tax on every click:** Every edit spawns a fresh `sd-cli` process, loads 5–17 GB of weights from NVMe, runs denoising (even for 3-step distilled models), and exits — adding ~15–25s of reload overhead every time.

This plan replaces both the UI model (tabs → **Gemini-style chat with persistent history**) and the backend runner (one-shot `sd-cli` → **persistent `sd-server` supervised by Elixir/OTP**):

- **Start a thread without an image** → automatic Text-to-Image.
- **Reply in the same thread** (`"give them both a blue shirt"`, `"make it sunset"`) → automatically chains the previous turn's output image as the next edit's reference image (no manual *"Use Output as Next Input"* button).
- **Attach a photo + prompt** → Instruction Edit inline.
- **Tap any earlier image → "Edit this"** → branches the next edit from that older turn without losing thread history.
- **Slide-out thread drawer** → **New Chat**, past threads with thumbnails and timestamps, rename/delete.
- **Sticky bottom composer** → **📎 attach image**, **preset pill** (auto-sets steps/CFG/guidance), **⚙ quick settings popover** (resolution / steps / CFG / guidance / seed / negative prompt), and **Send**.
- **Models & Downloads sheet** → shows every preset's cached vs. missing components with sizes, live background download progress, one-click **Pre-Download**, and custom preset creation (`/data/presets.json`).
- **Disconnect-proof progress** → every assistant turn stores its live state (`downloading` → `queued` → `loading` → `sampling` → `decoding` → `done`/`error`/`cancelled`). Lock your phone, close the tab, come back later, and the finished image is sitting right in the thread.

---

## 2. Why Phoenix LiveView + `sd-server` (over Livebook & Gradio)

| Concern | Gradio + `sd-cli` (current) | Livebook + `Kino` | Phoenix LiveView + `sd-server` (chosen) |
| --- | --- | --- | --- |
| Browser disconnect during run | Kills `sd-cli` | Survives via OTP | Survives via OTP + `Phoenix.PubSub` |
| Consecutive edit speed | ~15–25s reload every click | Warm via `sd-server` | Warm via `sd-server` (`127.0.0.1:8368`) |
| Mobile chat UI & sticky composer | Awkward tabs | Awkward notebook chrome | Native mobile-first Tailwind layout |
| Thread history drawer + lightbox | None | Manual `Kino.Frame` hacks | Natural LiveView streams & modals |
| Android image uploads | Needed `UPLOAD_BUFFER_HEAD` JS hack | Built-in | Native LiveView chunked uploads |
| Runtime footprint | Python + Gradio | BEAM + Livebook runtime | Slim Mix release (no Ecto, no Postgres, no Node) |

### Hardware Reality Check (RX 6700 XT, 12 GB VRAM)

- Ideogram 4.6 (`5.41 GB`) + Qwen3-VL-8B (`4.68 GB`) + FLUX.2 VAE (`0.31 GB`) ≈ `10.4 GB` before activations, so `--offload-to-cpu` and `--vae-tiling` remain required.
- `sd-server` eliminates process startup and weight re-reads between turns; it does **not** give HF's 24 GB A10G keystroke-realtime AOTI streaming. Expect fast warm turnarounds (especially at 3 steps with Ideogram 4.6 + eDMD-LADD LoRA), not as-you-type rendering.

---

## 3. Shared Cache Reuse (100%, Zero Re-Downloading)

Every Space manifest with `"mount_hf_cache": true` mounts the same host NVMe dataset (`/downloads/hf-cache` → `/cache/huggingface`, `HF_HOME=/cache/huggingface`).

1. **Download via `huggingface_hub` into `HF_HOME`:** A tiny helper (`scripts/hf_fetch.py`) reuses the exact `HF_HOME` Xet cache layout byte-for-byte (including resuming existing `.incomplete` blobs such as `qwen-image-edit-2511-Q4_K_M.gguf`) and emits newline-delimited JSON progress lines (`resolving`, `cache`, `progress`, `done`, `error`).
2. **Symlink resolved snapshot files into `sd-server`'s `--model-dir`:**
   ```text
   /data/sd-models/
   ├── diffusion_models/   -> symlinks to cached .gguf / .safetensors
   ├── text_encoders/      -> symlinks to cached CLIP-L / T5-XXL / Qwen-VL .gguf
   ├── vae/                -> symlinks to cached VAE .safetensors
   └── loras/              -> symlinks to cached LoRA .safetensors
   ```
3. **Refresh the server catalog:** After updating symlinks, call `POST http://127.0.0.1:8368/sdcpp/v1/models/refresh`.

> **Important:** Native `sd-server` APIs (`/sdcpp/v1/img_gen`) do **not** parse `<lora:name:weight>` tags inside `prompt`. LoRAs must be passed through structured API fields and discovered under `/data/sd-models/loras/`.

---

## 4. Data Model & Persistence (Zero Database Server)

Everything lives under `/data/` (mounted persistently on the host by `spaces-gateway`):

```text
/data/
├── threads/<thread_id>.json      # Thread title, timestamps, ordered messages
├── uploads/<upload_id>.png       # User-uploaded reference photos
├── outputs/<stamp>-<seed>.png    # Generated images (same naming as image-edit-studio)
├── outputs/<stamp>-<seed>.json   # Sidecar metadata (same schema as image-edit-studio)
├── presets.json                  # Custom user-added presets
└── sd-models/                    # Symlink farm pointing into /cache/huggingface
    ├── diffusion_models/
    ├── text_encoders/
    ├── vae/
    └── loras/
```

### Thread JSON Schema (`/data/threads/<thread_id>.json`)

```json
{
  "id": "thr_20261227_...",
  "title": "Blue shirt edit",
  "created_at": "2026-12-27T22:00:00Z",
  "updated_at": "2026-12-27T22:01:12Z",
  "messages": [
    {
      "id": "msg_001",
      "role": "user",
      "prompt": "give them both a blue shirt",
      "negative_prompt": "",
      "input_image": "uploads/abc123.png",
      "parent_image": null,
      "preset": "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)",
      "params": {"width": 768, "height": 768, "steps": 20, "cfg_scale": 1.0, "guidance": 2.5, "seed": -1},
      "created_at": "2026-12-27T22:00:00Z"
    },
    {
      "id": "msg_002",
      "role": "assistant",
      "reply_to": "msg_001",
      "status": "done",
      "stage": "done",
      "progress": 100,
      "job_id": "sdjob_...",
      "preset": "FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)",
      "output_image": "outputs/20261227T220112Z-1983982718.png",
      "seed": 1983982718,
      "elapsed_sec": 71.4,
      "error": null,
      "created_at": "2026-12-27T22:00:00Z",
      "finished_at": "2026-12-27T22:01:12Z"
    }
  ]
}
```

- Valid assistant `status` values: `downloading`, `queued`, `loading`, `sampling`, `decoding`, `done`, `error`, `cancelled`.
- `parent_image` records the auto-chained (or manually branched via `"Edit this"`) reference image when the user did not upload a fresh `input_image`.
- Atomic writes (`tmp` + `rename`) prevent corrupt thread JSON files if the container stops mid-write.
- On startup, any message left in an in-flight status (`downloading`, `queued`, `loading`, `sampling`, `decoding`) is reconciled cleanly to `error` with `"Interrupted by container restart"`.

---

## 5. Target Container & Process Layout

New template: `modules/services/spaces/templates/image-edit-chat/`

```text
modules/services/spaces/templates/image-edit-chat/
├── Dockerfile              # Multi-stage: sd-server (Vulkan) + Phoenix Mix release + slim runtime
├── space.json              # sdk: docker, port: 4000, gpu: vulkan, mount_hf_cache: true, idle_timeout: 60m
├── start.sh                # Starts sd-server (127.0.0.1:8368), waits for capabilities, starts Phoenix (0.0.0.0:4000)
├── smoke.sh                # Wakes Space, checks Vulkan, sd-server capabilities, /cache & /data, GET /healthz
├── scripts/
│   └── hf_fetch.py         # huggingface_hub downloader emitting JSON progress lines + symlink updater
└── app/                    # Phoenix LiveView app (--no-ecto --no-mailer, Tailwind dark mode, Req)
    ├── mix.exs
    ├── config/
    ├── lib/
    │   ├── studio/
    │   │   ├── application.ex
    │   │   ├── presets.ex          # 7 built-in presets + /data/presets.json merge
    │   │   ├── thread_store.ex     # Atomic JSON thread CRUD, auto-chain & branch resolution
    │   │   ├── downloader.ex       # GenServer + Port wrapping scripts/hf_fetch.py + PubSub progress
    │   │   ├── sd_client.ex        # Req client for sd-server /sdcpp/v1/*
    │   │   └── job_runner.ex       # FIFO queue GenServer polling jobs, cancel, metadata save, PubSub
    │   └── studio_web/
    │       ├── router.ex           # LiveView / + /threads/:id, media route /media/*, GET /healthz
    │       ├── controllers/        # Safe static serving of /data/{uploads,outputs} + healthz
    │       └── live/
    │           ├── chat_live.ex    # Main Gemini-style chat, drawer, lightbox, settings, models sheet
    │           └── chat_live.html.heex
    └── test/                       # ExUnit + Phoenix.LiveViewTest suite
```

### `space.json`

```json
{
  "title": "__SLUG__",
  "description": "Gemini-style image edit chat (Phoenix LiveView + persistent sd-server Vulkan)",
  "sdk": "docker",
  "port": 4000,
  "gpu": "vulkan",
  "idle_timeout": "60m",
  "startup_timeout": "120s",
  "health_path": "/healthz",
  "memory_limit": "24g",
  "mount_hf_cache": true
}
```

*(Auth is delegated to Caddy + Authelia SSO on `*.spaces.homelab.lan`, matching existing Spaces. Runtime image contains no Node.js — assets are compiled with standalone `esbuild` + `tailwind` during the Mix release build stage.)*

---

## 6. Built-in Presets (All 7)

All presets carry `mode`, `kind`, `recipe`, `model_repo`/`model_file`, `vae_repo`/`vae_file`, `clip_l_*`, `t5xxl_*`, `llm_*`, `lora_repo`/`lora_file`/`lora_scale`, `steps`, `cfg_scale`, `guidance`, `sampler`, and `extra_model_args`:

1. **`Ideogram 4.6 dev + 3-Step Distill LoRA (Q4_K_M, Fast Edit & T2I)`**
   - `leejet/Ideogram-4.6-dev-GGUF` (`ideogram_4.6-Q4_K_M.gguf`)
   - `Comfy-Org/flux2-dev` (`split_files/vae/flux2-vae.safetensors`)
   - `unsloth/Qwen3-VL-8B-Instruct-GGUF` (`Qwen3-VL-8B-Instruct-Q4_K_M.gguf`)
   - LoRA: `lvladikov/Ideogram-4.6-dev-Distill-3steps-eDMD-LADD-LoRA` (`ideogram46_3steps_edmd_ladd_rank_64_lora_comfyui.safetensors`, scale `1.0` — ComfyUI fused `qkv`/`o` keys match the GGUF natively)
   - Defaults: `steps=3`, `cfg_scale=1.0`, `guidance=0.0`, `sampler=euler`
2. **`Ideogram 4.6 dev (Q4_K_M, 12-Step Edit & T2I)`**
   - Same base components, no LoRA, `steps=12`, `cfg_scale=1.0`, `guidance=0.0`, `sampler=euler`
3. **`FLUX.1-Kontext-dev (Q4_K_S, Instruction Edit)`**
   - `QuantStack/FLUX.1-Kontext-dev-GGUF` (`Q4_K_S`), `ffxvs/vae-flux`, `comfyanonymous/flux_text_encoders`, `city96/t5-v1_1-xxl-encoder-gguf`
   - Defaults: `steps=20`, `cfg_scale=1.0`, `guidance=2.5`, `sampler=euler`
4. **`Qwen-Image-Edit-2511 (Q4_K_M, Multimodal Edit)`**
   - `unsloth/Qwen-Image-Edit-2511-GGUF` (`Q4_K_M`), `Comfy-Org/Qwen-Image_ComfyUI` VAE, `unsloth/Qwen2.5-VL-7B-Instruct-GGUF` (`Q4_K_M`), `extra_model_args: "qwen_image_zero_cond_t=true"`
   - Defaults: `steps=20`, `cfg_scale=2.5`, `guidance=0.0`, `sampler=euler`
5. **`Qwen-Image-Edit-2511 + MCNL NSFW LoRA (Q4_K_M, Multimodal Edit)`**
   - Same as #4 + LoRA `ScottzillaSystems/qwen-image-edit-plus-nsfw-lora` (`qwen-image-edit-plus-nsfw-lora.safetensors`, scale `1.0`)
   - Defaults: `steps=20`, `cfg_scale=2.5`, `guidance=0.0`, `sampler=euler`, `extra_model_args: "qwen_image_zero_cond_t=true"`
6. **`Chroma Unlocked (Q4_K_M, Uncensored T2I)`**
   - `silveroxides/Chroma-GGUF` (`q4_k_m`, newest version resolution), `ffxvs/vae-flux`, `city96/t5-v1_1-xxl-encoder-gguf`
   - Defaults: `steps=24`, `cfg_scale=4.0`, `guidance=0.0`, `sampler=euler`
7. **`FLUX.1-schnell (Q4_K_S, Fast 4-Step T2I)`**
   - `city96/FLUX.1-schnell-gguf` (`Q4_K_S`), `ffxvs/vae-flux`, `comfyanonymous/flux_text_encoders`, `city96/t5-v1_1-xxl-encoder-gguf`
   - Defaults: `steps=4`, `cfg_scale=1.0`, `guidance=0.0`, `sampler=euler`

---

## 7. Implementation Phases

### Phase 1 — Container, `sd-server`, and Cache Bridge
- Scaffold `modules/services/spaces/templates/image-edit-chat/` with multi-stage `Dockerfile`:
  - Stage 1 (`sd-builder`): build `sd-server` (and optionally `sd-cli`) from `leejet/stable-diffusion.cpp` with `-DCMAKE_BUILD_TYPE=Release -DSD_VULKAN=ON -DBUILD_SHARED_LIBS=OFF`.
  - Stage 2 (`elixir-builder`): compile Phoenix Mix release (`MIX_ENV=prod mix assets.deploy && mix release`) with standalone `tailwind` + `esbuild` (zero Node.js in final image).
  - Stage 3 (`runtime`): minimal Ubuntu 24.04 with Mesa Vulkan drivers (`libvulkan1`, `mesa-vulkan-drivers`, `vulkan-tools`, `libgomp1`), slim Python venv with `huggingface_hub` for `scripts/hf_fetch.py`, `sd-server` binary, and the Mix release.
- Implement `scripts/hf_fetch.py` with version-aware repo resolution (matching `image-edit-studio/app.py`), `HF_HOME` cache reuse, `.incomplete` resume, JSON progress lines, and symlink placement under `/data/sd-models/{diffusion_models,text_encoders,vae,loras}/`.
- Implement `start.sh` (launches `sd-server --listen-ip 127.0.0.1 --listen-port 8368 --model-dir /data/sd-models --offload-to-cpu --vae-tiling`, waits for `/sdcpp/v1/capabilities`, launches Phoenix release on `0.0.0.0:4000`) and `smoke.sh`.
- Add Python unit tests for `scripts/hf_fetch.py` (version resolution, cache hits, symlink placement, JSON event format).

### Phase 2 — OTP Backend (`Studio.*`) + ExUnit Tests
- `Studio.Presets`: all 7 built-in presets + `/data/presets.json` merging & validation.
- `Studio.ThreadStore`: atomic JSON read/write, thread list sorted by `updated_at` with last-image thumbnail, rename/delete, startup reconciliation of interrupted jobs, auto-chain image resolution (latest completed output or user attachment or explicit `parent_image` branch).
- `Studio.Downloader`: `GenServer` + `Port` driving `scripts/hf_fetch.py`, rolling log buffer, `Phoenix.PubSub` progress broadcasts, one-click preset pre-download, and post-symlink `POST /sdcpp/v1/models/refresh`.
- `Studio.SdClient`: `Req` HTTP client wrapping `/sdcpp/v1/capabilities`, `/sdcpp/v1/model-files`, `/sdcpp/v1/models/refresh`, `/sdcpp/v1/img_gen`, `/sdcpp/v1/jobs/{id}`, and `/sdcpp/v1/jobs/{id}/cancel`.
- `Studio.JobRunner`: FIFO GPU queue `GenServer` coordinating `Downloader` (when components aren't cached yet) → `SdClient` submission (using structured `model` + `lora` fields, `ref_images` for edit mode, `model_args` for Qwen 2511) → polling progress → saving PNG + `.json` sidecar to `/data/outputs/` → updating `ThreadStore` → broadcasting via `Phoenix.PubSub`.
- ExUnit tests covering presets, atomic thread persistence, auto-chaining/branching, download JSON parsing, FIFO queue state machine, cancel handling, and mocked `sd-server` HTTP contracts.

### Phase 3 — Mobile-First Gemini-Style LiveView UI + Tests
- Dark-mode responsive layout (works cleanly on phone portrait and desktop):
  - **Slide-out drawer** (collapsible sidebar on desktop, overlay drawer on mobile): **New Chat**, thread list with thumbnails & relative timestamps, delete/rename, and **Models & Downloads** button.
  - **Chat stream:**
    - User bubble with prompt text + thumbnail of uploaded or chained reference image (labeled `"editing previous"` or `"branched"` when implicit).
    - Assistant bubble with live progress bar (`downloading 64% (12.1 MB/s)` → `loading model` → `step 2/3` → `decoding`) and **Cancel** button during active runs.
    - Completed image inline with tap-to-open **lightbox** (zoom, download link, prompt/seed/elapsed metadata, and **"Edit this"** button that pins the image as the composer's next branch target).
    - Error bubble with concise reason and **Retry** button.
  - **Sticky bottom composer:**
    - Active reference chip when branching (`Editing <thumb> ×`) or attached photo preview via native LiveView `allow_upload`.
    - **📎 Attach** button (mobile photo picker safe, no Gradio unmount bug).
    - **Preset pill** dropdown (switching presets auto-updates steps/CFG/guidance defaults).
    - **⚙ Settings popover** (resolution, steps, CFG, guidance, seed, negative prompt, optional in-memory HF token).
    - Prompt textarea (Enter sends on desktop, Shift+Enter newline; mobile button tap sends).
  - **Models & Downloads modal/drawer:** preset component cache status & sizes, **Pre-Download** button with live progress bar, and custom preset form saving to `/data/presets.json`.
- `Phoenix.LiveViewTest` tests covering thread creation, message send (T2I vs. auto-chained edit vs. branched edit), PubSub live progress updates, reconnect replay, and preset default switching.
- Path-safety validation on `/media/*` serving (strictly confine to `/data/uploads/` and `/data/outputs/`, reject `..` traversal).

### Phase 4 — Side-by-Side Deployment & E2E Verification on `homelab`
1. Leave `image-edit-studio` untouched as fallback; deploy side-by-side as `image-edit-chat`:
   - Sync `modules/services/spaces/templates/image-edit-chat/` to `homelab` (`/apps/spaces/image-edit-chat/`).
   - Build via `spaces build image-edit-chat`.
   - Run `/apps/spaces/image-edit-chat/smoke.sh image-edit-chat`.
2. Live verification on `homelab`:
   - Confirm already-cached `FLUX.1-Kontext-dev` weights in `/downloads/hf-cache` are detected and symlinked with **0 bytes re-downloaded**.
   - Start a generation job, **disconnect the client/WebSocket mid-run**, and verify the job completes in the background and renders in the thread on reconnect.
   - Run **2 consecutive edits** in the same thread and record **cold-load vs. warm-model elapsed time** (verifying `sd-server` keeps weights hot on turn #2 and automatically chains turn #1's output as turn #2's reference image).
   - Verify **branching**: click `"Edit this"` on turn #1 after turn #2 completes and confirm turn #3 uses turn #1's image.
   - End-to-end test **Ideogram 4.6 dev + 3-Step Distill LoRA** (`steps=3`, `cfg_scale=1.0`, structured LoRA field via `sd-server`).
   - End-to-end test **Qwen-Image-Edit-2511 + MCNL NSFW LoRA** (`qwen_image_zero_cond_t=true`, structured LoRA field via `sd-server`).
   - Verify `spaces list` VRAM/idle behavior and confirm no interference with `spaces-gateway` gaming preemption.

### Phase 5 (Optional) — Busy-Aware Idle Timeout in `spaces-gateway`
- Add optional `"busy_path"` field to `space.json` in `pkgs/spaces-gateway/` (pointing at `/healthz` or `/api/busy` returning `{"busy": true|false}`).
- While `busy` is `true`, suppress idle sleep even when `ActiveStreams == 0` (so unattended downloads/jobs never get reaped), while **still honoring immediate 3s gaming preemption**.
- Add Go unit tests and run `nix build .#checks.x86_64-linux.spaces-gateway --no-link`.
- Requires a NixOS deploy (`./deploy.sh homelab`) from a machine with `nix`.

---

## 8. Settled Decisions (grilled 2026-12-27)

**Scope & rollout**
- Side-by-side as `image-edit-chat`; `image-edit-studio` untouched; fresh `/data/`, shared `/cache/huggingface`.
- Phases 1–4 only (`idle_timeout: "60m"`, no NixOS/`spaces-gateway` change). Phase 5 deferred.
- Single-user behind Authelia SSO. Deleting a thread also deletes its unreferenced `/data/uploads/` + `/data/outputs/` files and sidecars.
- Build vs. adopt: custom Phoenix LiveView + `sd-server` (alternatives considered: `leejet/sdcpp-webui` built into `sd-server`, Open WebUI + Pipe Function; neither gives auto-chain/"Edit this" + fast Space cold start + HF downloads sheet).

**Chat semantics**
- One reference image per turn: auto-chained previous output, "Edit this" branch, or one attached photo.
- `Editing <thumb> ×` chip detaches to pure T2I mid-thread; switching to a T2I-only preset (Chroma, FLUX.1-schnell) auto-detaches.
- Last-used preset persisted in `/data/ui_state.json`; default `Ideogram 4.6 dev + 3-Step Distill LoRA`. Send is blocked with an inline hint when an `edit`-only preset has no attached/chained image.
- Completed images: "Edit this" and "Regenerate" (fresh seed, new turn). Errors: "Retry".
- FIFO queue across threads; max 1 in-flight job per thread (Send locked on a busy thread).
- Uploads: EXIF auto-rotate (`scripts/image_prep.py`); default size `Auto (match input aspect)`, max side 1024, multiples of 16 (min 256); manual overrides 512², 768², 1024², 832×1216, 1216×832.

**Backend**
- `Studio.SdServer` supervises `sd-server` inside OTP with restart backoff; a crash fails only the active job.
- `hf_fetch.py` also writes per-preset `sd-server` recipe JSONs (`schema_version: 1`, `features: ["ref_images"]`, `model_args: "qwen_image_zero_cond_t=true"` for Qwen 2511) under `/data/sd-models/recipes/`; `sd-server` runs with `--lora-model-dir`; LoRAs go through structured API fields, never prompt tags.
- Missing weights auto-download on Send (live MB/s + Cancel). Models sheet is Pre-Download only (shared cache, no delete). Custom presets form kept; HF token in memory only.

**Platform constraints (verified in repo)**
- `spaces-gateway` counts open WebSockets as `activeStreams` (`internal/proxy/server.go:277-278`, `orchestrator/manager.go:459-467`). The LiveView client therefore disconnects after ~5 min hidden / ~10 min idle when not busy, and reconnects on focus.
- Phoenix `check_origin` must accept `https://<slug>.spaces.homelab.lan` behind Caddy + gateway; Caddy intercepts `/manifest.json`; `SECRET_KEY_BASE` is generated at runtime into `/data/.secret_key_base` (gitleaks); keep BEAM threads well under `Pids.Limit: 512`.
- pre-commit runs shellcheck, ruff, gitleaks on the template; there is no Elixir hook.

**Tickets** (dispatch held until usage is available; apply `ready-for-agent` to start)
- #14 scaffold + scripts -> #15 Phoenix backend -> #16 LiveView UI -> #17 homelab E2E (ready-for-human). Dispatcher quota gate idea: #18.

---

## 9. Overnight Verification Checklist / Exit Criteria

- [ ] `modules/services/spaces/templates/image-edit-chat/` builds cleanly (`sd-server` `-DSD_VULKAN=ON` + Phoenix Mix release + `scripts/hf_fetch.py`).
- [ ] All ExUnit + LiveView tests pass (`mix test`).
- [ ] `scripts/hf_fetch.py` passes `python3 -m py_compile` and unit tests (version resolution, cache hits, symlink placement, JSON progress events).
- [ ] `smoke.sh` passes on `homelab` (Vulkan, `sd-server` `/sdcpp/v1/capabilities` HTTP 200, writable `/cache/huggingface` & `/data`, `GET /healthz` HTTP 200).
- [ ] Cached `FLUX.1-Kontext-dev` weights in `/downloads/hf-cache` are reused with **0 bytes re-downloaded**.
- [ ] Mid-run WebSocket disconnect does **not** kill the job; reconnecting displays the completed image in thread history.
- [ ] Multi-turn auto-chaining and `"Edit this"` branching both send the expected reference image to `sd-server`.
- [ ] Cold vs. warm timings for 2 consecutive edits on the same preset are recorded and confirm `sd-server` keeps the model hot.
- [ ] `Ideogram 4.6 dev + 3-Step Distill LoRA` and `Qwen-Image-Edit-2511 + MCNL NSFW LoRA` both succeed through `sd-server` structured LoRA fields.
- [ ] *(If Phase 5 included)* `nix build .#checks.x86_64-linux.spaces-gateway --no-link` passes and busy Spaces do not idle-sleep.
