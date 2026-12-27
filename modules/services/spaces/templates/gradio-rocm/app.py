import os
import gradio as gr
import torch


def gpu_info() -> str:
    lines = [
        f"PyTorch: {torch.__version__}",
        f"CUDA/ROCm available: {torch.cuda.is_available()}",
        f"HSA_OVERRIDE_GFX_VERSION: {os.environ.get('HSA_OVERRIDE_GFX_VERSION', 'unset')}",
        f"HF_HOME: {os.environ.get('HF_HOME', 'unset')}",
    ]
    if torch.cuda.is_available():
        name = torch.cuda.get_device_name(0)
        free_b, total_b = torch.cuda.mem_get_info(0)
        lines.append(f"Device 0: {name}")
        lines.append(
            f"VRAM: {free_b / (1024**3):.2f} GB free / {total_b / (1024**3):.2f} GB total"
        )
        x = torch.randn((1024, 1024), device="cuda")
        _ = (x @ x).sum().item()
        lines.append("Matmul smoke test: OK")
    return "\n".join(lines)


def greet(name: str) -> str:
    return f"Hello {name or 'homelab'}!\n\n{gpu_info()}"


with gr.Blocks(title="Homelab ROCm Space") as demo:
    gr.Markdown("# Homelab ROCm Space\nVerified PyTorch + Gradio starter for RX 6700 XT.")
    inp = gr.Textbox(label="Name", placeholder="Johannes")
    out = gr.Textbox(label="Status", lines=8)
    btn = gr.Button("Run GPU Check", variant="primary")
    btn.click(greet, inputs=inp, outputs=out)
    demo.load(gpu_info, outputs=out)

if __name__ == "__main__":
    demo.launch(
        server_name=os.environ.get("GRADIO_SERVER_NAME", "0.0.0.0"),
        server_port=int(os.environ.get("GRADIO_SERVER_PORT", "7860")),
    )
