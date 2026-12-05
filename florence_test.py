import os
import sys
import time
from unittest.mock import patch

try:
    import torch
    from PIL import Image
    import transformers
except ImportError as exc:
    print(f"❌ Missing dependency: {exc}")
    print("Install required packages inside your active .venv first:")
    print("  pip install torch --index-url https://download.pytorch.org/whl/cpu")
    print("  pip install 'transformers>=4.56.0' Pillow timm einops")
    sys.exit(1)


def load_florence_model():
    """Load Florence-2 natively if supported by transformers, otherwise fallback with flash_attn patch."""
    t0 = time.perf_counter()

    # Modern transformers (>=4.56) supports Florence-2 natively without trust_remote_code or flash_attn
    if hasattr(transformers, "Florence2ForConditionalGeneration"):
        model_id = os.getenv("FLORENCE_MODEL_ID", "florence-community/Florence-2-base")
        print(f"🧠 Loading native model: {model_id} ...")
        model = transformers.Florence2ForConditionalGeneration.from_pretrained(
            model_id
        ).to(torch.float32)
        processor = transformers.AutoProcessor.from_pretrained(model_id)
        print(f"✅ Model loaded in {time.perf_counter() - t0:.2f}s")
        return model, processor

    # Fallback for older transformers (<4.50): patch out CUDA-only 'flash_attn' requirement on ARM/CPU
    from transformers.dynamic_module_utils import get_imports

    def _get_imports_no_flash_attn(filename):
        imports = get_imports(filename)
        if str(filename).endswith("modeling_florence2.py") and "flash_attn" in imports:
            imports.remove("flash_attn")
        return imports

    model_id = os.getenv("FLORENCE_MODEL_ID", "microsoft/Florence-2-base")
    print(f"🧠 Loading remote-code model: {model_id} ...")
    with patch("transformers.dynamic_module_utils.get_imports", _get_imports_no_flash_attn):
        model = transformers.AutoModelForCausalLM.from_pretrained(
            model_id,
            trust_remote_code=True,
            attn_implementation="eager",
            torch_dtype=torch.float32,
        )
        processor = transformers.AutoProcessor.from_pretrained(
            model_id,
            trust_remote_code=True,
        )
    print(f"✅ Model loaded in {time.perf_counter() - t0:.2f}s")
    return model, processor


def resolve_image_path() -> str:
    if len(sys.argv) > 1:
        return os.path.expanduser(sys.argv[1])

    candidates = [
        "/home/pi/live_snap.jpg",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_snap.jpg"),
        os.path.expanduser("~/test_still.jpg"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]


def main():
    image_path = resolve_image_path()
    # Default to '<CAPTION>' + greedy decoding (num_beams=1) for ~5x faster Pi 4 CPU inference.
    # Pass '<MORE_DETAILED_CAPTION>' as the 2nd CLI arg if you want a longer description.
    task_prompt = sys.argv[2] if len(sys.argv) > 2 else "<CAPTION>"

    if not os.path.isfile(image_path):
        print(f"❌ Image not found: {image_path}")
        print("Capture one first with: bash ./capture.sh")
        sys.exit(1)

    print(f"🖼️  Image: {image_path}")
    print(f"🎯 Task:  {task_prompt}")

    model, processor = load_florence_model()
    model.eval()

    image = Image.open(image_path).convert("RGB")

    start_time = time.perf_counter()
    inputs = processor(text=task_prompt, images=image, return_tensors="pt")
    with torch.inference_mode():
        generated_ids = model.generate(
            input_ids=inputs["input_ids"],
            pixel_values=inputs["pixel_values"],
            max_new_tokens=64 if task_prompt == "<CAPTION>" else 160,
            num_beams=1,
            do_sample=False,
        )

    generated_text = processor.batch_decode(generated_ids, skip_special_tokens=False)[0]
    result = processor.post_process_generation(
        generated_text,
        task=task_prompt,
        image_size=(image.width, image.height),
    )
    response_time = time.perf_counter() - start_time

    caption = result.get(task_prompt, result) if isinstance(result, dict) else result
    print(f"\n📝 Caption: {caption}")
    print(f"⏱️ Inference time: {response_time:.2f} seconds")


if __name__ == "__main__":
    main()
