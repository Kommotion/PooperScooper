"""Tests for #1 Anime Image Gen upgrades: MOSS-Image SFT, Anima-Gem-2.9B v3, Anima-2.9B Turbo 1.1, and Anima Ref Adapter v2."""

from __future__ import annotations

import asyncio
import json
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image as PILImage

from cogs import mts_image_jobs
from cogs.imagediffusion import (
    IMAGE_EDIT_MODEL_CHOICES,
    ImageDiffusion,
    ImageGenPrefView,
    _EDIT_MODEL_STATS_MODE,
    _imagegen_stats_kwargs,
)
from cogs.utils.constants import VERSION
from cogs.utils.identity_edit import build_identity_edit_creation
from cogs.utils.image_model_tips import (
    MODEL_CARD_STYLES,
    MODEL_STYLE,
    MODEL_TIPS,
    PICKER_MODELS,
    get_model_tips,
    picker_description,
    picker_label,
)
from cogs.utils.image_models import (
    ANIMA_29B_P1_TURBO11_POSITIVE,
    ANIMA_29B_P1_TURBO11_WORKFLOW_PATH,
    ANIMA_GEM_29B_V2_NEGATIVE,
    ANIMA_GEM_29B_V2_POSITIVE,
    ANIMA_GEM_29B_V2_WORKFLOW_PATH,
    ANIMA_REF_ADAPTER_V2_EDIT_NEGATIVE,
    ANIMA_REF_ADAPTER_V2_EDIT_POSITIVE_PREFIX,
    ANIMA_REF_ADAPTER_V2_EDIT_WORKFLOW_PATH,
    EDIT_MODELS,
    MOSS_IMAGE_SFT_WORKFLOW_PATH,
    NO_DEFAULT_NEGATIVE,
    NO_DEFAULT_POSITIVE,
    ComfyAnima29BP1Turbo11Model,
    ComfyAnimaGem29BV2Model,
    ComfyAnimaRefAdapterV2EditModel,
    ComfyMossImageSftModel,
    ImageCreation,
    Models,
    extract_generation_settings,
    is_edit_model,
    workflow_path_for,
    workflow_sample_facts,
)

_WORKFLOWS_DIR = (
    Path(__file__).resolve().parents[1]
    / "ComfyUI_New"
    / "user"
    / "default"
    / "workflows"
)


def _run(coro):
    return asyncio.run(coro)


def _png_bytes(size: tuple[int, int] = (32, 32), color=(90, 140, 220)) -> bytes:
    buf = BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_new_enum_members_workflow_paths_and_version_unchanged():
    assert VERSION == "2.10.2"

    assert Models.MOSS_IMAGE_SFT == "moss_image_sft"
    assert Models("moss_image_sft") is Models.MOSS_IMAGE_SFT
    assert Models("MOSS_IMAGE_SFT") is Models.MOSS_IMAGE_SFT

    assert Models.ANIMA_GEM_29B_V2 == "anima_gem_29b_v2"
    assert Models("anima_gem_29b_v2") is Models.ANIMA_GEM_29B_V2
    assert Models("ANIMA_GEM_29B_V2") is Models.ANIMA_GEM_29B_V2

    assert Models.ANIMA_29B_P1_TURBO11 == "anima_29b_p1_turbo11"
    assert Models("anima_29b_p1_turbo11") is Models.ANIMA_29B_P1_TURBO11
    assert Models("ANIMA_29B_P1_TURBO11") is Models.ANIMA_29B_P1_TURBO11

    assert Models.ANIMA_REF_ADAPTER_V2_EDIT == "anima_ref_adapter_v2_edit"
    assert Models("anima_ref_adapter_v2_edit") is Models.ANIMA_REF_ADAPTER_V2_EDIT
    assert Models("ANIMA_REF_ADAPTER_V2_EDIT") is Models.ANIMA_REF_ADAPTER_V2_EDIT

    assert Models.ANIMA_REF_ADAPTER_V2_EDIT in EDIT_MODELS
    assert is_edit_model(Models.ANIMA_REF_ADAPTER_V2_EDIT) is True
    assert is_edit_model(Models.MOSS_IMAGE_SFT) is False
    assert is_edit_model(Models.ANIMA_GEM_29B_V2) is False
    assert is_edit_model(Models.ANIMA_29B_P1_TURBO11) is False

    assert workflow_path_for(Models.MOSS_IMAGE_SFT) == MOSS_IMAGE_SFT_WORKFLOW_PATH
    assert workflow_path_for(Models.ANIMA_GEM_29B_V2) == ANIMA_GEM_29B_V2_WORKFLOW_PATH
    assert workflow_path_for(Models.ANIMA_29B_P1_TURBO11) == ANIMA_29B_P1_TURBO11_WORKFLOW_PATH
    assert workflow_path_for(Models.ANIMA_REF_ADAPTER_V2_EDIT) == ANIMA_REF_ADAPTER_V2_EDIT_WORKFLOW_PATH


def _moss_workflow_fixture() -> dict:
    return {
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ["41", 0]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "old negative"}},
        "14": {
            "class_type": "EmptyFlux2LatentImage",
            "inputs": {"width": 1024, "height": 1024, "batch_size": 1},
        },
        "4": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 0,
                "steps": 12,
                "cfg": 1.0,
                "sampler_name": "euler",
                "scheduler": "normal",
                "latent_image": ["14", 0],
            },
        },
        "41": {
            "class_type": "TextGenerateV2",
            "inputs": {"prompt": "", "sampling_mode": "on", "sampling_mode.seed": 0},
        },
    }


def _anima_ref_adapter_v2_workflow_fixture() -> dict:
    return {
        "72": {"class_type": "LoadImage", "inputs": {"image": "example.png"}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
        "14": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": 832, "height": 1216, "batch_size": 1},
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 0,
                "steps": 10,
                "cfg": 1.0,
                "sampler_name": "er_sde",
                "scheduler": "simple",
                "latent_image": ["14", 0],
            },
        },
    }


def test_new_anime_workflow_jsons_exist_with_expected_weights_and_nodes():
    required = (
        "MOSS_IMAGE_SFT_API.json",
        "ANIMA_GEM_29B_V2_API.json",
        "ANIMA_29B_P1_TURBO11_API.json",
        "ANIMA_REF_ADAPTER_V2_EDIT_API.json",
    )
    missing = [name for name in required if not (_WORKFLOWS_DIR / name).is_file()]
    if missing:
        pytest.skip(f"Missing workflow JSON(s) in this checkout: {', '.join(missing)}")

    # 1. MOSS-Image SFT (OPD Fast-12 LoRA path)
    moss_path = _WORKFLOWS_DIR / "MOSS_IMAGE_SFT_API.json"
    assert moss_path.is_file()
    moss = json.loads(moss_path.read_text(encoding="utf-8"))
    assert moss["1"]["class_type"] == "UNETLoader"
    assert moss["1"]["inputs"]["unet_name"] == "moss_image_sft_int8_convrot.safetensors"
    assert moss["2"]["class_type"] == "CLIPLoader"
    assert moss["2"]["inputs"]["clip_name"] == "qwen3.5_9b_w4a8_gptq.safetensors"
    assert moss["2"]["inputs"]["type"] == "moss_image"
    assert moss["3"]["class_type"] == "VAELoader"
    assert moss["3"]["inputs"]["vae_name"] == "flux2-vae_small.safetensors"
    assert moss["6"]["class_type"] == "CLIPTextEncode"
    assert moss["7"]["class_type"] == "CLIPTextEncode"
    assert moss["14"]["class_type"] == "EmptyFlux2LatentImage"
    assert moss["14"]["inputs"]["width"] == 1024
    assert moss["14"]["inputs"]["height"] == 1024
    assert moss["30"]["class_type"] == "LoraLoaderModelOnly"
    assert moss["30"]["inputs"]["lora_name"] == "moss_opd_fast12_v1.safetensors"
    assert float(moss["30"]["inputs"]["strength_model"]) == 1.0
    assert moss["31"]["class_type"] == "ModelSamplingAuraFlow"
    assert float(moss["31"]["inputs"]["shift"]) == 5.0
    assert moss["4"]["class_type"] == "KSampler"
    assert moss["4"]["inputs"]["steps"] == 12
    assert float(moss["4"]["inputs"]["cfg"]) == 1.0
    assert moss["4"]["inputs"]["sampler_name"] == "euler"
    assert moss["4"]["inputs"]["scheduler"] == "normal"
    assert moss["9"]["inputs"]["filename_prefix"] == "MOSS_Image_SFT_bot"
    assert moss["40"]["class_type"] == "PrimitiveStringMultiline"
    assert isinstance(moss["40"]["inputs"]["value"], str)
    assert "prompt engineer" in moss["40"]["inputs"]["value"]
    assert moss["41"]["class_type"] == "TextGenerateV2"
    assert moss["41"]["inputs"]["clip"] == ["2", 0]
    assert moss["41"]["inputs"]["system_prompt"] == ["40", 0]
    assert moss["41"]["inputs"]["max_length"] == 4096
    assert moss["41"]["inputs"]["sampling_mode"] == "on"
    assert moss["41"]["inputs"]["sampling_mode.seed"] == 0
    assert moss["6"]["inputs"]["text"] == ["41", 0]
    assert workflow_sample_facts(moss) == (12, "euler", ("moss_opd_fast12_v1",))

    # 2. Anima-Gem-2.9B v3
    gem_path = _WORKFLOWS_DIR / "ANIMA_GEM_29B_V2_API.json"
    assert gem_path.is_file()
    gem = json.loads(gem_path.read_text(encoding="utf-8"))
    assert gem["10"]["class_type"] == "UNETLoader"
    assert gem["10"]["inputs"]["unet_name"] == "Anima-Gem-2.9B-v3.safetensors"
    assert gem["6"]["class_type"] == "CLIPTextEncode"
    assert gem["7"]["class_type"] == "CLIPTextEncode"
    assert gem["14"]["class_type"] == "EmptyLatentImage"
    assert gem["14"]["inputs"]["width"] == 1024
    assert gem["14"]["inputs"]["height"] == 1024
    assert gem["3"]["class_type"] == "KSampler"
    assert gem["3"]["inputs"]["steps"] == 30
    assert float(gem["3"]["inputs"]["cfg"]) == 4.0
    assert gem["3"]["inputs"]["sampler_name"] == "er_sde"
    assert gem["3"]["inputs"]["scheduler"] == "simple"
    assert gem["9"]["inputs"]["filename_prefix"] == "Anima_Gem_29B_v3_bot"
    assert workflow_sample_facts(gem) == (30, "er_sde", ())

    # 3. Anima-2.9B-P1-Turbo1.1
    turbo_path = _WORKFLOWS_DIR / "ANIMA_29B_P1_TURBO11_API.json"
    assert turbo_path.is_file()
    turbo = json.loads(turbo_path.read_text(encoding="utf-8"))
    assert turbo["10"]["class_type"] == "UNETLoader"
    assert turbo["10"]["inputs"]["unet_name"] == "int8convrot_anima29BP1Turbo11_p1Turbo11.safetensors"
    assert turbo["6"]["class_type"] == "CLIPTextEncode"
    assert turbo["7"]["class_type"] == "CLIPTextEncode"
    assert turbo["14"]["class_type"] == "EmptyLatentImage"
    assert turbo["3"]["class_type"] == "KSampler"
    assert turbo["3"]["inputs"]["steps"] == 8
    assert float(turbo["3"]["inputs"]["cfg"]) == 1.0
    assert turbo["3"]["inputs"]["sampler_name"] == "euler"
    assert turbo["3"]["inputs"]["scheduler"] == "sgm_uniform"
    assert turbo["9"]["inputs"]["filename_prefix"] == "Anima_29B_P1_Turbo11_bot"
    assert workflow_sample_facts(turbo) == (8, "euler", ())

    # 4. Anima-Ref-Adapter v2 Edit
    ref_path = _WORKFLOWS_DIR / "ANIMA_REF_ADAPTER_V2_EDIT_API.json"
    assert ref_path.is_file()
    ref = json.loads(ref_path.read_text(encoding="utf-8"))
    assert ref["10"]["class_type"] == "UNETLoader"
    assert ref["10"]["inputs"]["unet_name"] == "anima-base-v1.0.safetensors"
    assert ref["72"]["class_type"] == "LoadImage"
    assert ref["72"]["inputs"]["image"] == "example.png"
    assert ref["6"]["class_type"] == "CLIPTextEncode"
    assert ref["7"]["class_type"] == "CLIPTextEncode"
    assert ref["14"]["class_type"] == "EmptyLatentImage"
    assert ref["14"]["inputs"]["width"] == 832
    assert ref["14"]["inputs"]["height"] == 1216
    assert ref["20"]["class_type"] == "LoraLoaderModelOnly"
    assert ref["20"]["inputs"]["lora_name"] == "anima-turbo-lora-v0.2.safetensors"
    assert float(ref["20"]["inputs"]["strength_model"]) == 1.0
    assert ref["21"]["class_type"] == "AnimaRefAdapter"
    assert ref["21"]["inputs"]["lora_name"] == "anima_ref_adapter_v2_r64.safetensors"
    assert float(ref["21"]["inputs"]["ref_guidance"]) == 1.0
    assert ref["21"]["inputs"]["correction"] == "apg"
    assert ref["21"]["inputs"]["image"] == ["72", 0]
    assert ref["3"]["class_type"] == "KSampler"
    assert ref["3"]["inputs"]["steps"] == 10
    assert float(ref["3"]["inputs"]["cfg"]) == 1.0
    assert ref["3"]["inputs"]["sampler_name"] == "er_sde"
    assert ref["3"]["inputs"]["scheduler"] == "simple"
    assert ref["9"]["inputs"]["filename_prefix"] == "Anima_Ref_Adapter_v2_bot"
    assert workflow_sample_facts(ref) == (10, "er_sde", ("anima-turbo-lora-v0.2",))


def test_moss_and_anima_generate_model_defaults_and_seed_patching(monkeypatch):
    monkeypatch.setattr("cogs.utils.image_models.random.getrandbits", lambda bits: 987654321)

    # MOSS-Image SFT: empty defaults, KSampler is node 4
    moss_model = ComfyMossImageSftModel()
    assert moss_model.name is Models.MOSS_IMAGE_SFT
    assert moss_model.workflow_path == MOSS_IMAGE_SFT_WORKFLOW_PATH
    assert moss_model.default_pos == NO_DEFAULT_POSITIVE == ""
    assert moss_model.default_neg == NO_DEFAULT_NEGATIVE == ""

    moss_img = ImageCreation("A rainy anime alley with an OPEN sign", Models.MOSS_IMAGE_SFT)
    pos, neg = moss_model._compose_prompts(moss_img)
    assert pos == "A rainy anime alley with an OPEN sign"
    assert neg == ""

    moss_graph = _moss_workflow_fixture()
    patched_moss = moss_model._apply_prompts_to_workflow(moss_graph, pos, neg, moss_img)
    assert patched_moss["41"]["inputs"]["prompt"] == pos
    assert patched_moss["6"]["inputs"]["text"] == ["41", 0]
    assert patched_moss["7"]["inputs"]["text"] == ""
    assert patched_moss["4"]["inputs"]["seed"] == 987654321
    assert patched_moss["41"]["inputs"]["sampling_mode.seed"] == 987654321
    assert moss_graph["4"]["inputs"]["seed"] == 0
    settings = extract_generation_settings(patched_moss)
    assert settings["seed"] == 987654321
    assert settings["width"] == 1024
    assert settings["height"] == 1024
    assert settings["steps"] == 12

    # Explicit requested_seed honored on MOSS node 4 and upsampler node 41
    moss_seeded = ImageCreation("alley", Models.MOSS_IMAGE_SFT, requested_seed=42)
    patched_moss_seeded = moss_model._apply_prompts_to_workflow(moss_graph, "alley", "", moss_seeded)
    assert patched_moss_seeded["4"]["inputs"]["seed"] == 42
    assert patched_moss_seeded["41"]["inputs"]["sampling_mode.seed"] == 42
    assert patched_moss_seeded["6"]["inputs"]["text"] == ["41", 0]

    # Anima-Gem-2.9B v3: masterpiece/best quality positive, recommended negative without score_
    gem_model = ComfyAnimaGem29BV2Model()
    assert gem_model.name is Models.ANIMA_GEM_29B_V2
    assert gem_model.default_pos == ANIMA_GEM_29B_V2_POSITIVE == "masterpiece, best quality,"
    assert gem_model.default_neg == ANIMA_GEM_29B_V2_NEGATIVE
    assert "score_" not in gem_model.default_pos.lower()
    assert "score_" not in gem_model.default_neg.lower()
    assert "3d" in gem_model.default_neg
    assert "bad hands" in gem_model.default_neg

    # Anima-2.9B Turbo 1.1: masterpiece/best quality positive, empty negative (CFG 1)
    turbo_model = ComfyAnima29BP1Turbo11Model()
    assert turbo_model.name is Models.ANIMA_29B_P1_TURBO11
    assert turbo_model.default_pos == ANIMA_29B_P1_TURBO11_POSITIVE == "masterpiece, best quality,"
    assert turbo_model.default_neg == NO_DEFAULT_NEGATIVE == ""


def test_anima_ref_adapter_v2_edit_prompt_patching_seed_size_and_cleanup(monkeypatch):
    ref_graph = _anima_ref_adapter_v2_workflow_fixture()
    model = ComfyAnimaRefAdapterV2EditModel()
    assert model.name is Models.ANIMA_REF_ADAPTER_V2_EDIT
    assert model.workflow_path == ANIMA_REF_ADAPTER_V2_EDIT_WORKFLOW_PATH

    # 1. Prepends quality prefix when instruction does not start with masterpiece
    img = ImageCreation(
        "1girl, sitting in a cozy cafe holding coffee",
        Models.ANIMA_REF_ADAPTER_V2_EDIT,
        edit_width=1024,
        edit_height=1024,
        requested_seed=1337,
    )
    patched = model._apply_prompts_to_workflow(ref_graph, img.prompt, "", img)
    assert patched["6"]["inputs"]["text"] == (
        f"{ANIMA_REF_ADAPTER_V2_EDIT_POSITIVE_PREFIX} 1girl, sitting in a cozy cafe holding coffee"
    )
    assert patched["7"]["inputs"]["text"] == ANIMA_REF_ADAPTER_V2_EDIT_NEGATIVE
    assert patched["3"]["inputs"]["seed"] == 1337
    # Keeps workflow default 832x1216 instead of copying source edit_width/edit_height
    assert patched["14"]["inputs"]["width"] == 832
    assert patched["14"]["inputs"]["height"] == 1216

    # 2. Does not duplicate masterpiece prefix when already present (case-insensitive)
    img_prefixed = ImageCreation(
        "Masterpiece, best quality, 1girl, standing on a rooftop at sunset",
        Models.ANIMA_REF_ADAPTER_V2_EDIT,
        requested_seed=2026,
    )
    patched_prefixed = model._apply_prompts_to_workflow(ref_graph, img_prefixed.prompt, "", img_prefixed)
    assert patched_prefixed["6"]["inputs"]["text"] == img_prefixed.prompt
    assert patched_prefixed["3"]["inputs"]["seed"] == 2026

    # 3. End-to-end generate() uploads ephemeral image to node 72 and deletes upload + output
    uploaded_names: list[str] = []
    submitted: list[dict] = []
    deleted_inputs: list[tuple[str, str, str]] = []
    deleted_outputs: list[list] = []

    monkeypatch.setattr(
        "cogs.utils.comfy_client.upload_image",
        lambda data, filename, host, port: (
            uploaded_names.append(filename)
            or {"load_name": filename, "name": filename, "subfolder": "", "type": "input"}
        ),
    )
    monkeypatch.setattr(
        "cogs.utils.comfy_client.post_prompt",
        lambda prompt, host, port: submitted.append(prompt) or {"prompt_id": "ref-1"},
    )
    monkeypatch.setattr(
        "cogs.utils.comfy_client.wait_for_result",
        lambda pid, host, port, timeout_sec=600.0: [{"filename": "ref_out.png", "subfolder": "", "type": "output"}],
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

    model._ui_workflow_template = ref_graph
    edit_job = ImageCreation(
        "1girl, beach, sunset",
        Models.ANIMA_REF_ADAPTER_V2_EDIT,
        source_image_bytes=_png_bytes(),
        edit_width=1024,
        edit_height=1024,
        requested_seed=777,
    )
    out, instruction, neg, gen_time = _run(model.generate(edit_job))
    assert len(out.images) == 1
    assert instruction == "1girl, beach, sunset"
    assert neg == ""
    assert gen_time >= 0
    assert len(uploaded_names) == 1
    assert submitted[0]["72"]["inputs"]["image"] == uploaded_names[0]
    assert submitted[0]["6"]["inputs"]["text"] == "masterpiece, best quality, safe, 1girl, beach, sunset"
    assert submitted[0]["7"]["inputs"]["text"] == ANIMA_REF_ADAPTER_V2_EDIT_NEGATIVE
    assert submitted[0]["3"]["inputs"]["seed"] == 777
    assert submitted[0]["14"]["inputs"]["width"] == 832
    assert submitted[0]["14"]["inputs"]["height"] == 1216
    assert deleted_inputs == [(uploaded_names[0], "", "input")]
    assert deleted_outputs == [[{"filename": "ref_out.png", "subfolder": "", "type": "output"}]]


def test_picker_order_labels_edit_choices_stats_and_tips():
    # Generate picker has 12 models, with the 3 new anime models between existing anime & realism
    picker_models = [m for m, _, _ in PICKER_MODELS]
    assert len(picker_models) == 12
    idx_obs_ill = picker_models.index(Models.ONE_OBSESSION_ILLUSTRIOUS)
    idx_krea = picker_models.index(Models.KREA2_TURBO)
    assert picker_models[idx_obs_ill + 1 : idx_krea] == [
        Models.ANIMA_GEM_29B_V2,
        Models.ANIMA_29B_P1_TURBO11,
        Models.MOSS_IMAGE_SFT,
    ]

    assert picker_label(Models.MOSS_IMAGE_SFT) == "[General][SFW] MOSS-Image SFT (plain English)"
    assert picker_label(Models.ANIMA_GEM_29B_V2) == "[Anime][NSFW] Anima-Gem-2.9B v3 (tags + English)"
    assert picker_label(Models.ANIMA_29B_P1_TURBO11) == "[Anime][NSFW] Anima-2.9B Turbo 1.1 (fast, tags + English)"

    assert "plain-english" in picker_description(Models.MOSS_IMAGE_SFT).lower()
    assert "pixiv" in picker_description(Models.ANIMA_GEM_29B_V2).lower()
    assert "8-step" in picker_description(Models.ANIMA_29B_P1_TURBO11).lower()

    # Slash command generate choices match PICKER_MODELS (12 <= 25 Discord limit)
    generate_cmd = ImageDiffusion.imagegen_group.get_command("generate")
    gen_choices = generate_cmd.get_parameter("model").choices
    assert len(gen_choices) == 12
    assert [c.value for c in gen_choices] == [m.value for m in picker_models]
    assert [c.name for c in gen_choices] == [picker_label(m) for m in picker_models]

    view = ImageGenPrefView(None)
    assert len(view.model_select.options) == 12
    assert [opt.label for opt in view.model_select.options] == [picker_label(m) for m in picker_models]

    # Edit choices: 5 total, existing 4 untouched in order, 5th is Anima Ref Adapter v2
    assert len(IMAGE_EDIT_MODEL_CHOICES) == 5
    assert [(c.name, c.value) for c in IMAGE_EDIT_MODEL_CHOICES[:4]] == [
        ("Krea 2 General (objects / scenes / restyle)", Models.KREA2_GENERAL_EDIT.value),
        ("Krea 2 Identity (people / likeness)", Models.KREA2_IDENTITY_EDIT.value),
        ("FLUX 3 Klein (fast general edit)", Models.FLUX3_KLEIN_EDIT.value),
        ("Qwen-Image 2.1 Turbo (text / restore / cutout)", Models.QWEN_IMAGE_21_EDIT.value),
    ]
    assert IMAGE_EDIT_MODEL_CHOICES[4].value == Models.ANIMA_REF_ADAPTER_V2_EDIT.value
    assert "Anima Ref Adapter v2" in IMAGE_EDIT_MODEL_CHOICES[4].name

    # Stats mode and MTS generate validation
    assert _EDIT_MODEL_STATS_MODE[Models.ANIMA_REF_ADAPTER_V2_EDIT] == "anima_ref_adapter_v2_edit"
    source = (_png_bytes(), "char.png", 1024, 1024)
    creation = build_identity_edit_creation(
        source, None, "sitting in a cafe", model=Models.ANIMA_REF_ADAPTER_V2_EDIT
    )
    stats = _imagegen_stats_kwargs(creation, seconds=4.2, success=True)
    assert stats["edit_mode"] == "anima_ref_adapter_v2_edit"
    assert stats["model"] == "anima_ref_adapter_v2_edit"

    for gen_model in (Models.MOSS_IMAGE_SFT, Models.ANIMA_GEM_29B_V2, Models.ANIMA_29B_P1_TURBO11):
        assert mts_image_jobs.parse_generate_model(gen_model.value) is gen_model
    with pytest.raises(mts_image_jobs.JobError):
        mts_image_jobs.parse_generate_model(Models.ANIMA_REF_ADAPTER_V2_EDIT.value)

    # Tips & style metadata for all 4 new models
    for m in (
        Models.MOSS_IMAGE_SFT,
        Models.ANIMA_GEM_29B_V2,
        Models.ANIMA_29B_P1_TURBO11,
        Models.ANIMA_REF_ADAPTER_V2_EDIT,
    ):
        assert m in MODEL_STYLE
        assert m in MODEL_CARD_STYLES
        assert m.value in MODEL_TIPS

    moss_tips = get_model_tips(Models.MOSS_IMAGE_SFT).lower()
    assert "plain english" in moss_tips
    assert "background" in moss_tips
    assert "quotes" in moss_tips

    assert MODEL_CARD_STYLES[Models.ANIMA_GEM_29B_V2].display_name == "Anima-Gem-2.9B v3"
    assert MODEL_CARD_STYLES[Models.ANIMA_GEM_29B_V2].short_name == "Anima-Gem v3"

    gem_tips = get_model_tips(Models.ANIMA_GEM_29B_V2).lower()
    assert "anima-gem-2.9b v3" in gem_tips
    assert "hybrid" in gem_tips
    assert "spaces" in gem_tips
    assert "@artist" in gem_tips
    assert "score_" in gem_tips

    turbo_tips = get_model_tips(Models.ANIMA_29B_P1_TURBO11).lower()
    assert "hybrid" in turbo_tips
    assert "8-step" in turbo_tips
    assert "spaces" in turbo_tips
    assert "@artist" in turbo_tips
    assert "score_" in turbo_tips

    ref_tips = get_model_tips(Models.ANIMA_REF_ADAPTER_V2_EDIT).lower()
    assert "reference" in ref_tips
    assert "scene" in ref_tips and "pose" in ref_tips
    assert "2d anime" in ref_tips
