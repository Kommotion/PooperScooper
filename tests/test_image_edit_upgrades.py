"""Tests for #3 Image Edit upgrades: Krea 2 General, FLUX 3 Klein, and Qwen-Image 2.1 Edit."""

from __future__ import annotations

import asyncio
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image as PILImage

from cogs import mts_image_jobs
from cogs.imagediffusion import (
    IMAGE_EDIT_MODEL_CHOICES,
    ImageDiffusion,
    _imagegen_stats_kwargs,
    build_generation_card,
    generation_caption,
    release_source_bytes,
)
from cogs.utils.identity_edit import build_identity_edit_creation
from cogs.utils.image_models import (
    EDIT_MODELS,
    FLUX3_KLEIN_EDIT_WORKFLOW_PATH,
    KREA2_EDIT_MAX_PIXELS,
    KREA2_GENERAL_EDIT_WORKFLOW_PATH,
    KREA2_IDENTITY_EDIT_WORKFLOW_PATH,
    QWEN_IMAGE_21_EDIT_WORKFLOW_PATH,
    ComfyFlux3KleinEditModel,
    ComfyKrea2GeneralEditModel,
    ComfyKrea2IdentityEditModel,
    ComfyQwenImage21EditModel,
    ImageCreation,
    Models,
    is_edit_model,
    extract_generation_settings,
    validate_krea2_edit_lora_stack,
    verify_workflow_loras_exist,
    workflow_path_for,
    workflow_sample_facts,
)
from cogs.utils.image_result_card import format_card_header

_WORKFLOWS_DIR = (
    Path(__file__).resolve().parents[1]
    / "ComfyUI_New"
    / "user"
    / "default"
    / "workflows"
)


def _run(coro):
    return asyncio.run(coro)


def _png_bytes(mode: str = "RGB", size: tuple[int, int] = (16, 16), color=(120, 80, 200)) -> bytes:
    buf = BytesIO()
    PILImage.new(mode, size, color).save(buf, format="PNG")
    return buf.getvalue()


def _krea2_workflow_fixture(
    lora_name: str = "krea2_general_edit_v2.safetensors",
    *,
    ref_boost: float = 1.4,
) -> dict:
    return {
        "55": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "krea2_turbo_int8_convrot.safetensors", "weight_dtype": "default"},
        },
        "71": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"model": ["55", 0], "lora_name": lora_name, "strength_model": 1.0},
        },
        "72": {"class_type": "LoadImage", "inputs": {"image": "example.png"}},
        "73": {"class_type": "VAEEncode", "inputs": {"pixels": ["72", 0], "vae": ["57", 0]}},
        "82": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1024, "height": 1024, "batch_size": 1}},
        "79": {
            "class_type": "Krea2EditModelPatch",
            "inputs": {
                "model": ["71", 0],
                "source_latent": ["73", 0],
                "ref_boost": ref_boost,
                "fit_mode": "fit",
                "vae": ["57", 0],
                "source_image": ["72", 0],
                "target_latent": ["82", 0],
            },
        },
        "84": {"class_type": "Krea2EditGroundedEncode", "inputs": {"prompt": ""}},
        "85": {"class_type": "Krea2EditGroundedEncode", "inputs": {"prompt": ""}},
        "53": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 0,
                "steps": 8,
                "cfg": 1,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1,
                "model": ["79", 0],
                "positive": ["84", 0],
                "negative": ["85", 0],
                "latent_image": ["82", 0],
            },
        },
    }


def _flux3_edit_workflow_fixture() -> dict:
    return {
        "10": {"class_type": "UNETLoader", "inputs": {"unet_name": "flux3-image-klein-int8-convrot.safetensors"}},
        "11": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_4b_int8_convrot.safetensors", "type": "flux3"}},
        "12": {"class_type": "VAELoader", "inputs": {"vae_name": "flux2-vae.safetensors"}},
        "72": {"class_type": "LoadImage", "inputs": {"image": "example.png"}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["11", 0]}},
        "7": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["6", 0]}},
        "17": {
            "class_type": "ReferenceMultiLatent",
            "inputs": {
                "positive": ["6", 0],
                "negative": ["7", 0],
                "vae": ["12", 0],
                "resolution": "resize",
                "resolution.megapixels": 1.0,
                "images.image0": ["72", 0],
            },
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 0,
                "steps": 16,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["10", 0],
                "positive": ["17", 0],
                "negative": ["17", 1],
                "latent_image": ["17", 2],
            },
        },
    }


def _qwen21_edit_workflow_fixture() -> dict:
    return {
        "10": {"class_type": "UNETLoader", "inputs": {"unet_name": "qwen_image_2.1_turbo_int8_convrot.safetensors"}},
        "11": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_8b_w4a8.safetensors", "type": "qwen_image"}},
        "12": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"}},
        "14": {"class_type": "QwenImage21Cache", "inputs": {"model": ["10", 0], "device": "auto", "dtype": "int8"}},
        "72": {"class_type": "LoadImage", "inputs": {"image": "example.png"}},
        "20": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "clip": ["11", 0],
                "prompt": "",
                "negative_prompt": "",
                "vae": ["12", 0],
                "resolution": 1024,
                "images.image_1": ["72", 0],
            },
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 0,
                "steps": 8,
                "cfg": 1,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1,
                "model": ["14", 0],
                "positive": ["20", 0],
                "negative": ["20", 1],
                "latent_image": ["20", 2],
            },
        },
    }


def test_edit_models_enum_helpers_and_workflow_paths():
    assert EDIT_MODELS == frozenset({
        Models.KREA2_IDENTITY_EDIT,
        Models.KREA2_GENERAL_EDIT,
        Models.FLUX3_KLEIN_EDIT,
        Models.QWEN_IMAGE_21_EDIT,
        Models.ANIMA_REF_ADAPTER_V2_EDIT,
    })
    for model in EDIT_MODELS:
        assert is_edit_model(model) is True
        assert is_edit_model(model.value) is True
    assert is_edit_model(Models.KREA2_TURBO) is False
    assert is_edit_model("not_a_model") is False
    assert is_edit_model(None) is False

    assert workflow_path_for(Models.KREA2_IDENTITY_EDIT) == KREA2_IDENTITY_EDIT_WORKFLOW_PATH
    assert workflow_path_for(Models.KREA2_GENERAL_EDIT) == KREA2_GENERAL_EDIT_WORKFLOW_PATH
    assert workflow_path_for(Models.FLUX3_KLEIN_EDIT) == FLUX3_KLEIN_EDIT_WORKFLOW_PATH
    assert workflow_path_for(Models.QWEN_IMAGE_21_EDIT) == QWEN_IMAGE_21_EDIT_WORKFLOW_PATH


def _krea2_general_efficient_workflow_fixture() -> dict:
    return {
        "71": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_general_edit_v2.safetensors", "strength_model": 1.0},
        },
        "72": {"class_type": "LoadImage", "inputs": {"image": "example.png"}},
        "84": {"class_type": "Krea2EditGroundedEncode", "inputs": {"prompt": ""}},
        "85": {"class_type": "Krea2EditGroundedEncode", "inputs": {"prompt": ""}},
        "90": {
            "class_type": "Krea2EfficientEdit",
            "inputs": {
                "model": ["71", 0],
                "positive": ["84", 0],
                "negative": ["85", 0],
                "image": ["72", 0],
                "seed": 0,
                "ref_boost": 1.4,
                "steps": 8,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "simple",
            },
        },
    }


def test_all_four_edit_workflow_jsons_exist_and_have_required_wiring():
    required = (
        "KREA2_IDENTITY_EDIT_API.json",
        "KREA2_GENERAL_EDIT_API.json",
        "FLUX3_KLEIN_EDIT_API.json",
        "QWEN_IMAGE_21_EDIT_API.json",
    )
    missing = [name for name in required if not (_WORKFLOWS_DIR / name).is_file()]
    if missing:
        pytest.skip(f"Missing workflow JSON(s) in this checkout: {', '.join(missing)}")

    # 1. Krea 2 Identity Edit
    id_path = _WORKFLOWS_DIR / "KREA2_IDENTITY_EDIT_API.json"
    assert id_path.is_file()
    id_graph = json.loads(id_path.read_text(encoding="utf-8"))
    assert id_graph["71"]["class_type"] == "LoraLoaderModelOnly"
    assert id_graph["71"]["inputs"]["lora_name"] == "krea2_identity_edit_v2.safetensors"
    assert float(id_graph["71"]["inputs"]["strength_model"]) == 1.0
    id_patch = id_graph["79"]
    assert id_patch["class_type"] == "Krea2EditModelPatch"
    assert id_patch["inputs"]["target_latent"] == ["82", 0]
    assert id_patch["inputs"]["vae"] == ["57", 0]
    assert id_patch["inputs"]["source_image"] == ["72", 0]
    assert id_patch["inputs"]["fit_mode"] == "fit"

    # 2. Krea 2 General Edit (Krea2EfficientEdit)
    gen_path = _WORKFLOWS_DIR / "KREA2_GENERAL_EDIT_API.json"
    assert gen_path.is_file()
    gen_graph = json.loads(gen_path.read_text(encoding="utf-8"))
    assert gen_graph["71"]["class_type"] == "LoraLoaderModelOnly"
    assert gen_graph["71"]["inputs"]["lora_name"] == "krea2_general_edit_v2.safetensors"
    assert float(gen_graph["71"]["inputs"]["strength_model"]) == 1.0
    assert "79" not in gen_graph
    assert "82" not in gen_graph
    assert "53" not in gen_graph
    gen_eff = gen_graph["90"]
    assert gen_eff["class_type"] == "Krea2EfficientEdit"
    assert gen_eff["inputs"]["model"] == ["71", 0]
    assert gen_eff["inputs"]["positive"] == ["84", 0]
    assert gen_eff["inputs"]["negative"] == ["85", 0]
    assert gen_eff["inputs"]["vae"] == ["57", 0]
    assert gen_eff["inputs"]["image"] == ["72", 0]
    assert gen_eff["inputs"]["mode"] == "crop"
    assert float(gen_eff["inputs"]["crop_after"]) == pytest.approx(0.25)
    assert float(gen_eff["inputs"]["max_crop"]) == pytest.approx(0.7)
    assert float(gen_eff["inputs"]["ref_boost"]) == pytest.approx(1.4)
    assert float(gen_eff["inputs"]["ref_boost_a"]) == pytest.approx(1.0)
    assert gen_eff["inputs"]["steps"] == 8
    assert float(gen_eff["inputs"]["cfg"]) == 1.0
    assert gen_eff["inputs"]["sampler_name"] == "euler"
    assert gen_eff["inputs"]["scheduler"] == "simple"
    assert gen_eff["inputs"]["batch_size"] == 1
    assert gen_graph["84"]["inputs"]["grounding_px"] == 768
    assert gen_graph["85"]["inputs"]["grounding_px"] == 768
    assert gen_graph["29"]["inputs"]["filename_prefix"] == "krea2_general_edit_bot"
    assert gen_graph["29"]["inputs"]["images"] == ["90", 0]

    # 3. FLUX 3 Klein Edit
    f3_path = _WORKFLOWS_DIR / "FLUX3_KLEIN_EDIT_API.json"
    assert f3_path.is_file()
    f3_graph = json.loads(f3_path.read_text(encoding="utf-8"))
    f3_nodes = [n for n in f3_graph.values() if isinstance(n, dict)]
    assert not any(n.get("class_type") == "ModelSamplingFlux" for n in f3_nodes)
    assert f3_graph["10"]["class_type"] == "UNETLoader"
    assert f3_graph["10"]["inputs"]["unet_name"] == "flux3-image-klein-int8-convrot.safetensors"
    assert f3_graph["11"]["class_type"] == "CLIPLoader"
    assert f3_graph["11"]["inputs"]["clip_name"] == "qwen3vl_4b_int8_convrot.safetensors"
    assert f3_graph["11"]["inputs"]["type"] == "flux3"
    assert f3_graph["12"]["inputs"]["vae_name"] == "flux2-vae.safetensors"
    assert f3_graph["7"]["class_type"] == "ConditioningZeroOut"
    ref = f3_graph["17"]
    assert ref["class_type"] == "ReferenceMultiLatent"
    assert ref["inputs"]["positive"] == ["6", 0]
    assert ref["inputs"]["negative"] == ["7", 0]
    assert ref["inputs"]["vae"] == ["12", 0]
    assert ref["inputs"]["resolution"] == "resize"
    assert float(ref["inputs"]["resolution.megapixels"]) == 1.0
    assert ref["inputs"]["images.image0"] == ["72", 0]
    assert f3_graph["3"]["class_type"] == "KSampler"
    assert f3_graph["3"]["inputs"]["model"] == ["10", 0]
    assert f3_graph["3"]["inputs"]["positive"] == ["17", 0]
    assert f3_graph["3"]["inputs"]["negative"] == ["17", 1]
    assert f3_graph["3"]["inputs"]["latent_image"] == ["17", 2]
    assert f3_graph["3"]["inputs"]["steps"] == 16
    assert float(f3_graph["3"]["inputs"]["cfg"]) == 1.0
    assert f3_graph["3"]["inputs"]["sampler_name"] == "euler"
    assert f3_graph["3"]["inputs"]["scheduler"] == "simple"
    assert float(f3_graph["3"]["inputs"]["denoise"]) == 1.0
    assert f3_graph["9"]["inputs"]["filename_prefix"] == "flux3_klein_edit_bot"

    # 4. Qwen-Image 2.1 Edit
    q_path = _WORKFLOWS_DIR / "QWEN_IMAGE_21_EDIT_API.json"
    assert q_path.is_file()
    q_graph = json.loads(q_path.read_text(encoding="utf-8"))
    assert q_graph["10"]["inputs"]["unet_name"] == "qwen_image_2.1_turbo_int8_convrot.safetensors"
    assert q_graph["11"]["inputs"]["clip_name"] == "qwen3vl_8b_w4a8.safetensors"
    assert q_graph["11"]["inputs"]["type"] == "qwen_image"
    assert q_graph["12"]["inputs"]["vae_name"] == "qwen_image_2.1_vae_bf16.safetensors"
    assert q_graph["14"]["class_type"] == "QwenImage21Cache"
    assert q_graph["14"]["inputs"]["device"] == "auto"
    assert q_graph["14"]["inputs"]["dtype"] == "int8"
    enc = q_graph["20"]
    assert enc["class_type"] == "TextEncodeQwenImage21"
    assert enc["inputs"]["resolution"] == 1024
    assert enc["inputs"]["images.image_1"] == ["72", 0]
    assert q_graph["3"]["inputs"]["steps"] == 8
    assert float(q_graph["3"]["inputs"]["cfg"]) == 1.0
    assert q_graph["3"]["inputs"]["sampler_name"] == "euler"
    assert q_graph["3"]["inputs"]["scheduler"] == "simple"
    assert float(q_graph["3"]["inputs"]["denoise"]) == 1.0
    assert q_graph["3"]["inputs"]["model"] == ["14", 0]
    assert q_graph["3"]["inputs"]["positive"] == ["20", 0]
    assert q_graph["3"]["inputs"]["negative"] == ["20", 1]
    assert q_graph["3"]["inputs"]["latent_image"] == ["20", 2]
    assert q_graph["9"]["inputs"]["filename_prefix"] == "qwen21_edit_bot"


@pytest.mark.parametrize(
    ("model_cls", "enum_val", "lora_name"),
    [
        (ComfyKrea2IdentityEditModel, Models.KREA2_IDENTITY_EDIT, "krea2_identity_edit_v2.safetensors"),
        (ComfyKrea2GeneralEditModel, Models.KREA2_GENERAL_EDIT, "krea2_general_edit_v2.safetensors"),
    ],
)
def test_krea2_edit_hard_2mp_cap_including_explicit_output_dimensions(model_cls, enum_val, lora_name):
    model = model_cls()
    workflow = _krea2_workflow_fixture(lora_name=lora_name)

    # 1. Oversized edit_width / edit_height
    img_big_edit = ImageCreation("restyle", enum_val, edit_width=2048, edit_height=2048)
    patched = model._apply_prompts_to_workflow(workflow, "restyle", "", img_big_edit)
    w = patched["82"]["inputs"]["width"]
    h = patched["82"]["inputs"]["height"]
    assert w % 64 == 0 and h % 64 == 0
    assert w * h <= KREA2_EDIT_MAX_PIXELS

    # 2. Explicit output_width / output_height > 2 MP (applied via apply_standard_latent_size)
    for out_w, out_h in ((2048, 2048), (1536, 1536), (2048, 1024)):
        img_override = ImageCreation(
            "restyle",
            enum_val,
            edit_width=1024,
            edit_height=1024,
            output_width=out_w,
            output_height=out_h,
        )
        patched_override = model._apply_prompts_to_workflow(workflow, "restyle", "", img_override)
        cw = patched_override["82"]["inputs"]["width"]
        ch = patched_override["82"]["inputs"]["height"]
        assert cw % 64 == 0 and ch % 64 == 0
        assert cw * ch <= KREA2_EDIT_MAX_PIXELS

    # 3. Extreme aspect ratio where short side hits 64px floor still respects hard <= 2 MP cap
    img_strip = ImageCreation("restyle", enum_val, edit_width=40000, edit_height=64)
    patched_strip = model._apply_prompts_to_workflow(workflow, "restyle", "", img_strip)
    sw = patched_strip["82"]["inputs"]["width"]
    sh = patched_strip["82"]["inputs"]["height"]
    assert sw % 64 == 0 and sh % 64 == 0
    assert sw * sh <= KREA2_EDIT_MAX_PIXELS


def test_validate_krea2_edit_lora_stack_rules():
    # Single Identity LoRA @ 1.0 passes
    validate_krea2_edit_lora_stack({
        "71": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_identity_edit_v2.safetensors", "strength_model": 1.0},
        }
    })

    # Single General LoRA @ 1.0 passes
    validate_krea2_edit_lora_stack({
        "71": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_general_edit_v2.safetensors", "strength_model": 1.0},
        }
    })

    # Blended 0.6 + 0.6 passes
    validate_krea2_edit_lora_stack({
        "71": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_identity_edit_v2.safetensors", "strength_model": 0.6},
        },
        "72": {
            "class_type": "LoraLoader",
            "inputs": {"lora_name": "krea2_general_edit_v2.safetensors", "strength_model": 0.6},
        },
    })

    # Stacked 1.0 + 1.0 raises ValueError
    stacked_full = {
        "71": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_identity_edit_v2.safetensors", "strength_model": 1.0},
        },
        "72": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_general_edit_v2.safetensors", "strength_model": 1.0},
        },
    }
    with pytest.raises(ValueError, match="Unsafe Krea 2 edit LoRA stack"):
        validate_krea2_edit_lora_stack(stacked_full)

    # Stacked 0.8 + 0.6 raises ValueError
    stacked_asym = {
        "71": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_identity_edit_v2.safetensors", "strength_model": 0.8},
        },
        "72": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_general_edit_v2.safetensors", "strength_model": 0.6},
        },
    }
    with pytest.raises(ValueError, match="Unsafe Krea 2 edit LoRA stack"):
        validate_krea2_edit_lora_stack(stacked_asym)

    # Bypassed second LoRA (mode=4) passes
    validate_krea2_edit_lora_stack({
        "71": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {"lora_name": "krea2_identity_edit_v2.safetensors", "strength_model": 1.0},
        },
        "72": {
            "class_type": "LoraLoaderModelOnly",
            "mode": 4,
            "inputs": {"lora_name": "krea2_general_edit_v2.safetensors", "strength_model": 1.0},
        },
    })

    # Preparing a Krea 2 edit workflow automatically invokes stack validation
    model = ComfyKrea2GeneralEditModel()
    bad_workflow = _krea2_workflow_fixture("krea2_general_edit_v2.safetensors")
    bad_workflow["71b"] = {
        "class_type": "LoraLoaderModelOnly",
        "inputs": {"lora_name": "krea2_identity_edit_v2.safetensors", "strength_model": 1.0},
    }
    with pytest.raises(ValueError, match="Unsafe Krea 2 edit LoRA stack"):
        model._apply_prompts_to_workflow(
            bad_workflow, "test", "", ImageCreation("test", Models.KREA2_GENERAL_EDIT)
        )


def test_graceful_error_when_krea2_general_edit_lora_missing(tmp_path, monkeypatch):
    workflow = _krea2_workflow_fixture("krea2_general_edit_v2.safetensors")

    with pytest.raises(RuntimeError, match="krea2_general_edit_v2.safetensors"):
        verify_workflow_loras_exist(workflow, comfy_host="127.0.0.1", loras_dir=tmp_path)

    # Remote host skips local disk check when loras_dir is not forced
    verify_workflow_loras_exist(workflow, comfy_host="192.168.1.50")

    # End-to-end generate() fails cleanly before uploading or posting when missing
    monkeypatch.setattr("cogs.utils.image_models.COMFY_LORAS_DIR", str(tmp_path))
    upload_called = False
    post_called = False

    def fake_upload(*args, **kwargs):
        nonlocal upload_called
        upload_called = True
        return {"load_name": "x.png", "name": "x.png", "subfolder": "", "type": "input"}

    def fake_post(*args, **kwargs):
        nonlocal post_called
        post_called = True
        return {"prompt_id": "p1"}

    monkeypatch.setattr("cogs.utils.comfy_client.upload_image", fake_upload)
    monkeypatch.setattr("cogs.utils.comfy_client.post_prompt", fake_post)

    model = ComfyKrea2GeneralEditModel()
    model._ui_workflow_template = workflow
    img = ImageCreation("swap background", Models.KREA2_GENERAL_EDIT, source_image_bytes=_png_bytes())

    with pytest.raises(RuntimeError, match="krea2_general_edit_v2.safetensors"):
        _run(model.generate(img))
    assert upload_called is False
    assert post_called is False

    # Once the file exists in tmp_path, the check passes
    (tmp_path / "krea2_general_edit_v2.safetensors").write_bytes(b"stub")
    verify_workflow_loras_exist(workflow, comfy_host="127.0.0.1", loras_dir=tmp_path)


def test_qwen21_edit_preserves_rgba_and_converts_opaque_to_rgb(monkeypatch):
    transparent_png = _png_bytes(mode="RGBA", size=(16, 16), color=(255, 0, 0, 0))
    opaque_rgba_png = _png_bytes(mode="RGBA", size=(16, 16), color=(20, 40, 60, 255))
    rgb_png = _png_bytes(mode="RGB", size=(16, 16), color=(20, 40, 60))

    payloads = [transparent_png, opaque_rgba_png, rgb_png]
    deleted_inputs: list[tuple[str, str, str]] = []
    deleted_outputs: list[list] = []

    monkeypatch.setattr(
        "cogs.utils.comfy_client.upload_image",
        lambda data, filename, host, port: {
            "load_name": filename,
            "name": filename,
            "subfolder": "",
            "type": "input",
        },
    )
    monkeypatch.setattr("cogs.utils.comfy_client.post_prompt", lambda prompt, host, port: {"prompt_id": "q1"})
    monkeypatch.setattr(
        "cogs.utils.comfy_client.wait_for_result",
        lambda pid, host, port, timeout_sec=600.0: [{"filename": "out.png", "subfolder": "", "type": "output"}],
    )
    monkeypatch.setattr(
        "cogs.utils.comfy_client.get_image_bytes",
        lambda **kwargs: payloads.pop(0),
    )
    monkeypatch.setattr(
        "cogs.utils.comfy_client.delete_media_file",
        lambda name, subfolder="", image_type="input": deleted_inputs.append((name, subfolder, image_type)),
    )
    monkeypatch.setattr(
        "cogs.utils.comfy_client.delete_media_files",
        lambda infos: deleted_outputs.append(list(infos)),
    )

    model = ComfyQwenImage21EditModel()
    model._ui_workflow_template = _qwen21_edit_workflow_fixture()

    # 1. Transparent RGBA cutout stays RGBA with alpha intact
    img1 = ImageCreation("remove background", Models.QWEN_IMAGE_21_EDIT, source_image_bytes=_png_bytes())
    out1, _, _, _ = _run(model.generate(img1))
    assert out1.images[0].mode == "RGBA"
    assert out1.images[0].getpixel((0, 0))[3] == 0

    # 2. Fully opaque 4-channel PNG becomes RGB
    img2 = ImageCreation("fix lighting", Models.QWEN_IMAGE_21_EDIT, source_image_bytes=_png_bytes())
    out2, _, _, _ = _run(model.generate(img2))
    assert out2.images[0].mode == "RGB"

    # 3. 3-channel RGB PNG stays RGB
    img3 = ImageCreation("sharpen photo", Models.QWEN_IMAGE_21_EDIT, source_image_bytes=_png_bytes())
    out3, _, _, _ = _run(model.generate(img3))
    assert out3.images[0].mode == "RGB"

    assert len(deleted_inputs) == 3
    assert all(name.startswith("bot_edit_") and name.endswith(".png") for name, _, _ in deleted_inputs)
    assert len(deleted_outputs) == 3


@pytest.mark.parametrize(
    ("model_cls", "enum_val", "workflow_factory"),
    [
        (ComfyKrea2IdentityEditModel, Models.KREA2_IDENTITY_EDIT, lambda: _krea2_workflow_fixture("krea2_identity_edit_v2.safetensors", ref_boost=2.0)),
        (ComfyKrea2GeneralEditModel, Models.KREA2_GENERAL_EDIT, lambda: _krea2_workflow_fixture("krea2_general_edit_v2.safetensors", ref_boost=1.4)),
        (ComfyFlux3KleinEditModel, Models.FLUX3_KLEIN_EDIT, _flux3_edit_workflow_fixture),
        (ComfyQwenImage21EditModel, Models.QWEN_IMAGE_21_EDIT, _qwen21_edit_workflow_fixture),
    ],
)
def test_all_four_edit_models_use_ephemeral_upload_and_privacy_cleanup(
    tmp_path, monkeypatch, model_cls, enum_val, workflow_factory
):
    (tmp_path / "krea2_identity_edit_v2.safetensors").write_bytes(b"ok")
    (tmp_path / "krea2_general_edit_v2.safetensors").write_bytes(b"ok")
    monkeypatch.setattr("cogs.utils.image_models.COMFY_LORAS_DIR", str(tmp_path))

    uploaded_names: list[str] = []
    submitted: list[dict] = []
    deleted_inputs: list[tuple[str, str, str]] = []
    deleted_outputs: list[list] = []

    def fake_upload(data, filename, host, port):
        uploaded_names.append(filename)
        return {"load_name": filename, "name": filename, "subfolder": "", "type": "input"}

    def fake_post(prompt, host, port):
        submitted.append(prompt)
        return {"prompt_id": "edit-1"}

    monkeypatch.setattr("cogs.utils.comfy_client.upload_image", fake_upload)
    monkeypatch.setattr("cogs.utils.comfy_client.post_prompt", fake_post)
    monkeypatch.setattr(
        "cogs.utils.comfy_client.wait_for_result",
        lambda pid, host, port, timeout_sec=600.0: [{"filename": "res.png", "subfolder": "", "type": "output"}],
    )
    monkeypatch.setattr("cogs.utils.comfy_client.get_image_bytes", lambda **kwargs: _png_bytes())
    monkeypatch.setattr(
        "cogs.utils.comfy_client.delete_media_file",
        lambda name, subfolder="", image_type="input": deleted_inputs.append((name, subfolder, image_type)),
    )
    monkeypatch.setattr(
        "cogs.utils.comfy_client.delete_media_files",
        lambda infos: deleted_outputs.append(list(infos)),
    )

    model = model_cls()
    model._ui_workflow_template = workflow_factory()
    img = ImageCreation("make the sky sunset", enum_val, source_image_bytes=_png_bytes())
    output, instruction, negative, gen_time = _run(model.generate(img))

    assert len(output.images) == 1
    assert instruction == "make the sky sunset"
    assert negative == ""
    assert gen_time >= 0
    assert len(uploaded_names) == 1
    assert uploaded_names[0].startswith("bot_edit_") and uploaded_names[0].endswith(".png")
    assert submitted[0]["72"]["inputs"]["image"] == uploaded_names[0]
    assert deleted_inputs == [(uploaded_names[0], "", "input")]
    assert deleted_outputs == [[{"filename": "res.png", "subfolder": "", "type": "output"}]]


def test_krea2_general_efficient_edit_patching_stats_and_source_2mp_cap(tmp_path, monkeypatch):
    workflow = _krea2_general_efficient_workflow_fixture()

    # workflow_sample_facts extracts steps, sampler, and LoRA from Krea2EfficientEdit
    assert workflow_sample_facts(workflow) == (8, "euler", ("krea2_general_edit_v2",))

    model = ComfyKrea2GeneralEditModel()
    img = ImageCreation(
        "swap the mug for a glass",
        Models.KREA2_GENERAL_EDIT,
        requested_seed=424242,
        edit_strength=1.75,
    )
    patched = model._apply_prompts_to_workflow(workflow, "swap the mug for a glass", "", img)
    assert patched["84"]["inputs"]["prompt"] == "swap the mug for a glass"
    assert patched["85"]["inputs"]["prompt"] == ""
    assert patched["90"]["inputs"]["seed"] == 424242
    assert float(patched["90"]["inputs"]["ref_boost"]) == pytest.approx(1.75)

    settings = extract_generation_settings(patched)
    assert settings["seed"] == 424242
    assert settings["steps"] == 8
    assert settings["sampler"] == "euler"
    assert settings["scheduler"] == "simple"
    assert settings["cfg"] == pytest.approx(1.0)

    # Oversized source image bytes (> 2,000,000 px) are downscaled before upload
    (tmp_path / "krea2_general_edit_v2.safetensors").write_bytes(b"ok")
    monkeypatch.setattr("cogs.utils.image_models.COMFY_LORAS_DIR", str(tmp_path))
    uploaded_payloads: list[bytes] = []

    def fake_upload(data, filename, host, port):
        uploaded_payloads.append(data)
        return {"load_name": filename, "name": filename, "subfolder": "", "type": "input"}

    monkeypatch.setattr("cogs.utils.comfy_client.upload_image", fake_upload)
    monkeypatch.setattr("cogs.utils.comfy_client.post_prompt", lambda prompt, host, port: {"prompt_id": "ge-1"})
    monkeypatch.setattr(
        "cogs.utils.comfy_client.wait_for_result",
        lambda pid, host, port, timeout_sec=600.0: [{"filename": "res.png", "subfolder": "", "type": "output"}],
    )
    monkeypatch.setattr("cogs.utils.comfy_client.get_image_bytes", lambda **kwargs: _png_bytes())
    monkeypatch.setattr("cogs.utils.comfy_client.delete_media_file", lambda *a, **kw: None)
    monkeypatch.setattr("cogs.utils.comfy_client.delete_media_files", lambda *a, **kw: None)

    big_png = _png_bytes(size=(2048, 2048))
    model._ui_workflow_template = workflow
    img_big = ImageCreation(
        "swap background",
        Models.KREA2_GENERAL_EDIT,
        source_image_bytes=big_png,
        requested_seed=7,
    )
    _run(model.generate(img_big))
    assert len(uploaded_payloads) == 1
    with PILImage.open(BytesIO(uploaded_payloads[0])) as uploaded_im:
        uw, uh = uploaded_im.size
    assert uw % 64 == 0 and uh % 64 == 0
    assert uw * uh <= KREA2_EDIT_MAX_PIXELS


def test_imagegen_edit_choices_default_backcompat_and_privacy_cleanup():
    edit_cmd = ImageDiffusion.imagegen_group.get_command("edit")
    param_names = [p.name for p in edit_cmd.parameters]
    assert param_names == ["image", "model", "instruction"]
    model_param = edit_cmd.get_parameter("model")
    assert model_param is not None
    assert model_param.required is True
    assert [(c.name, c.value) for c in model_param.choices] == [
        ("Krea 2 General (objects / scenes / restyle)", Models.KREA2_GENERAL_EDIT.value),
        ("Krea 2 Identity (people / likeness)", Models.KREA2_IDENTITY_EDIT.value),
        ("FLUX 3 Klein (fast general edit)", Models.FLUX3_KLEIN_EDIT.value),
        ("Qwen-Image 2.1 Turbo (text / restore / cutout)", Models.QWEN_IMAGE_21_EDIT.value),
        ("Anima Ref Adapter v2 (anime character restage)", Models.ANIMA_REF_ADAPTER_V2_EDIT.value),
    ]
    assert [(c.name, c.value) for c in IMAGE_EDIT_MODEL_CHOICES] == [
        (c.name, c.value) for c in model_param.choices
    ]

    # build_identity_edit_creation defaults to KREA2_IDENTITY_EDIT for backcompat
    source = (_png_bytes(), "photo.png", 1024, 1024)
    default_creation = build_identity_edit_creation(source, None, "add sunglasses")
    assert default_creation.model is Models.KREA2_IDENTITY_EDIT

    # Explicit model parameter works for all 4 edit models & release_source_bytes clears them
    expected_stats_modes = {
        Models.KREA2_IDENTITY_EDIT: "identity_edit",
        Models.KREA2_GENERAL_EDIT: "general_edit",
        Models.FLUX3_KLEIN_EDIT: "flux3_klein_edit",
        Models.QWEN_IMAGE_21_EDIT: "qwen_image_21_edit",
    }
    for edit_model, expected_mode in expected_stats_modes.items():
        creation = build_identity_edit_creation(source, None, "change lighting", model=edit_model)
        assert creation.model is edit_model
        assert creation.source_image_bytes is not None

        stats = _imagegen_stats_kwargs(creation, seconds=2.5, success=True)
        assert stats["edit_mode"] == expected_mode
        assert stats["width"] == 1024
        assert stats["height"] == 1024

        header = format_card_header(creation)
        assert header.startswith("-# **Edit** · ")
        caption = generation_caption(creation, "change lighting", attribution="<@1>")
        assert caption.startswith("**Edit:**")

        release_source_bytes(creation)
        assert creation.source_image_bytes is None

    # Halloweenify (retain_source=True) still preserves source bytes
    halloween = build_identity_edit_creation(source, None, "spooky", retain_source=True)
    release_source_bytes(halloween)
    assert halloween.source_image_bytes is not None

    # MTS generate jobs reject all 4 edit models
    for edit_model in EDIT_MODELS:
        with pytest.raises(mts_image_jobs.JobError):
            mts_image_jobs.parse_generate_model(edit_model.value)


def test_prompt_detail_button_guards_all_new_edit_models():
    async def scenario():
        for edit_model in (
            Models.KREA2_GENERAL_EDIT,
            Models.FLUX3_KLEIN_EDIT,
            Models.QWEN_IMAGE_21_EDIT,
        ):
            img = ImageCreation("test edit", edit_model, source_image_bytes=None)
            card = build_generation_card(
                img,
                positive="test edit",
                negative="",
                gen_time=1.0,
                author_id=7,
                guild_id=11,
            )

            edit_click = SimpleNamespace(
                user=SimpleNamespace(id=7),
                response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await card.edit_regenerate_button(edit_click, None)
            edit_msg = edit_click.response.send_message.await_args.args[0]
            assert "Option editing isn’t available" in edit_msg

            regen_click = SimpleNamespace(
                user=SimpleNamespace(id=8),
                response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await card.regenerate_button(regen_click, None)
            regen_msg = regen_click.response.send_message.await_args.args[0]
            assert "source image is no longer available" in regen_msg

    _run(scenario())
