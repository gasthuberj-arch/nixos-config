import os
import subprocess
import gradio as gr


def vulkan_summary() -> str:
    try:
        res = subprocess.run(
            ["vulkaninfo", "--summary"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        output = res.stdout or res.stderr
    except Exception as exc:
        output = f"vulkaninfo failed: {exc}"
    return (
        f"HF_HOME: {os.environ.get('HF_HOME', 'unset')}\n\n"
        f"{output.strip()}"
    )


with gr.Blocks(title="Homelab Vulkan Space") as demo:
    gr.Markdown(
        "# Homelab Vulkan Space\nZero-ROCm starter ready for llama.cpp / whisper.cpp / sd.cpp Vulkan workloads."
    )
    out = gr.Textbox(label="Vulkan Devices", lines=18)
    btn = gr.Button("Refresh Vulkan Summary", variant="primary")
    btn.click(vulkan_summary, outputs=out)
    demo.load(vulkan_summary, outputs=out)

if __name__ == "__main__":
    demo.launch(
        server_name=os.environ.get("GRADIO_SERVER_NAME", "0.0.0.0"),
        server_port=int(os.environ.get("GRADIO_SERVER_PORT", "7860")),
    )
