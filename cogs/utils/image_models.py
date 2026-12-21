import asyncio
import typing
import time
import logging
import json
import copy
import random
import os
import uuid
from io import BytesIO
from pathlib import Path, PurePosixPath

import discord
from typing import Literal, Optional
import functools
from enum import Enum, StrEnum

from PIL import Image

from cogs.utils import comfy_client


WAI_ILLUSTRIOUS_PATH = r".\ComfyUI_New\models\checkpoints\waiIllustriousSDXL_v170.safetensors"

# ComfyUI API workflow JSON paths
WAI_ILLUSTRIOUS_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\WAI-ILLUSTRIOUS-SDXL_API.json"
ANIMA_AESTHETIC_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\ANIMA_AESTHETIC_API.json"
ONE_OBSESSION_ILLUSTRIOUS_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\ONE_OBSESSION_ILLUSTRIOUS_API.json"
ONE_OBSESSION_ANIMA_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\ONE_OBSESSION_ANIMA_API.json"
MOSS_IMAGE_SFT_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\MOSS_IMAGE_SFT_API.json"
ANIMA_GEM_29B_V2_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\ANIMA_GEM_29B_V2_API.json"
ANIMA_29B_P1_TURBO11_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\ANIMA_29B_P1_TURBO11_API.json"
KREA2_TURBO_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\KREA2_TURBO_INT8_API.json"
KREA2_TURBO_ENHANCE_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\KREA2_TURBO_INT8_API_ENHANCE.json"
REDCRAFT_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\REDCRAFT_KREA2_API.json"
REDCRAFT_ENHANCE_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\REDCRAFT_KREA2_API_ENHANCE.json"
KREA2_IDENTITY_EDIT_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\KREA2_IDENTITY_EDIT_API.json"
KREA2_GENERAL_EDIT_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\KREA2_GENERAL_EDIT_API.json"
FLUX3_KLEIN_EDIT_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\FLUX3_KLEIN_EDIT_API.json"
QWEN_IMAGE_21_EDIT_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\QWEN_IMAGE_21_EDIT_API.json"
ANIMA_REF_ADAPTER_V2_EDIT_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\ANIMA_REF_ADAPTER_V2_EDIT_API.json"
KLEIN_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\KLEIN_API.json"
QWEN_IMAGE_21_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\QWEN_IMAGE_21_TURBO_INT8_API.json"
LUSTIFY_KREA2_WORKFLOW_PATH = r".\ComfyUI_New\user\default\workflows\LUSTIFY_KREA2_API.json"

_DEFAULT_COMFY_LORAS_DIR = r".\ComfyUI_New\models\loras"
COMFY_LORAS_DIR = _DEFAULT_COMFY_LORAS_DIR
KREA2_EDIT_MAX_PIXELS = 2_000_000
KREA2_EDIT_LORA_STACK_MAX_STRENGTH = 0.65
_KREA2_IDENTITY_LORA_STEM = "krea2_identity_edit_v2"
_KREA2_GENERAL_LORA_STEM = "krea2_general_edit_v2"
_LOCAL_COMFY_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})

# System prompt used by the official Krea UI "prompt enhance" path (shortened slightly for Discord UX).
KREA2_LLM_ENHANCE_SYSTEM_PROMPT = (
    "You are an expert prompt engineer for text-to-image models. Your task is to expand the user's prompt "
    "into a highly effective image-generation prompt.\n\n"
    "Think step by step about the request before writing the answer:\n"
    "- What is the subject and mood?\n"
    "- What visual styles, mediums, and lighting options would fit?\n"
    "- What composition, framing, and grounded details will help the text-to-image model?\n\n"
    "Then output a single expanded prompt paragraph.\n\n"
    "Follow these rules strictly:\n"
    "1. Preserve all original subjects, actions, colors, and spatial relationships. Do not invent new major objects.\n"
    "2. Write a prompt a text-to-image model can parse cleanly. One cohesive paragraph. No bullets, JSON, or markdown.\n"
    "3. Do not emit planning tags or wrappers in the answer body.\n"
    "4. If the user requests visible text, specify exact words in quotes.\n"
    "5. Do not invent highly specific clothing, colors, or scene details unless the input supports them.\n"
    "6. If the user's prompt is already detailed, lightly polish rather than heavily expanding.\n"
    "7. When the user requests a medium (photo, illustration, anime, etc.), honor it.\n\n"
    "User's Input:\n\n"
)

WAI_ILLUSTRIOUS_POSITIVE_PROMPT = "masterpiece,best quality,amazing quality"
WAI_ILLUSTRIOUS_NEGATIVE_PROMPT = "bad quality,worst quality,worst detail,sketch,censor,"
# Base Anima Aesthetic: official guide says avoid score_* (can push into slop).
ANIMA_AESTHETIC_POSITIVE = "masterpiece, best quality,"
ANIMA_AESTHETIC_NEGATIVE = "worst quality, low quality, blurry, jpeg artifacts, lowres, censor, chromatic aberration"
# One Obsession Anima creator recommended tags.
ONE_OBSESSION_ANIMA_POSITIVE = "masterpiece, best quality, score_9, score_8, score_7, absurdres, newest, very aesthetic, amazing quality, highres,"
ONE_OBSESSION_ANIMA_NEGATIVE = "worst quality, low quality, score_1, score_2, score_3, artist name, blurry, jpeg artifacts, lowres, censor,"
# One Obsession Illustrious (SDXL).
ONE_OBSESSION_ILLUSTRIOUS_POSITIVE = "masterpiece, best quality, amazing quality,"
ONE_OBSESSION_ILLUSTRIOUS_NEGATIVE = "worst quality, bad hands, bad quality, bad anatomy, jpeg artifacts, signature, watermark,"
# Anima-Gem-2.9B v3: pure 2D Pixiv style, hybrid tags + natural language; avoid score_ tags.
ANIMA_GEM_29B_V2_POSITIVE = "masterpiece, best quality,"
ANIMA_GEM_29B_V2_NEGATIVE = (
    "worst quality, low quality, blurry, jpeg artifacts, watermark, signature, text, "
    "3d, cgi, 2.5d, semi-realistic, photorealistic, plastic skin, bad anatomy, bad hands, "
    "extra fingers, fused fingers, missing fingers, mutated hands, deformed eyes"
)
# Anima-2.9B-P1-Turbo1.1: fast 8-step distilled at CFG 1 (negatives ignored).
ANIMA_29B_P1_TURBO11_POSITIVE = "masterpiece, best quality,"
# Anima-Ref-Adapter v2 edit: trained with tag prompts; fixed negative prompt.
ANIMA_REF_ADAPTER_V2_EDIT_POSITIVE_PREFIX = "masterpiece, best quality, safe,"
ANIMA_REF_ADAPTER_V2_EDIT_NEGATIVE = (
    "worst quality, low quality, artist name, blurry, jpeg artifacts, chromatic aberration"
)

NO_DEFAULT_POSITIVE = ""
NO_DEFAULT_NEGATIVE = ""

log = logging.getLogger(__name__)


def to_thread(func: typing.Callable) -> typing.Coroutine:
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)
    return wrapper


class NsfwLevel(StrEnum):
    GENERAL = 'general'
    SENSITIVE = 'sensitive'
    NSFW = 'nsfw'
    EXPLICIT = 'explicit'
    NOT_SPECIFIED = 'not_specified'

    @classmethod
    def _missing_(cls, value):
        # Check against name (case-insensitive)
        for member in cls:
            if member.name.lower() == value.lower():
                return member
        raise ValueError(f"{value} is not a valid {cls.__name__}")


class Models(StrEnum):
    ANIME_WAI_ILLUSTRIOUS = "anime_wai_illustrious"
    ANIMA_AESTHETIC = "anima_aesthetic"
    ONE_OBSESSION_ILLUSTRIOUS = "one_obsession_illustrious"
    ONE_OBSESSION_ANIMA = "one_obsession_anima"
    MOSS_IMAGE_SFT = "moss_image_sft"
    ANIMA_GEM_29B_V2 = "anima_gem_29b_v2"
    ANIMA_29B_P1_TURBO11 = "anima_29b_p1_turbo11"
    KREA2_TURBO = "krea2_turbo"
    FLUX3_KLEIN_INT8 = "flux3_klein_int8"
    REDCRAFT = "redcraft"
    QWEN_IMAGE_21 = "qwen_image_21"
    LUSTIFY = "lustify"
    KREA2_IDENTITY_EDIT = "krea2_identity_edit"
    KREA2_GENERAL_EDIT = "krea2_general_edit"
    FLUX3_KLEIN_EDIT = "flux3_klein_edit"
    QWEN_IMAGE_21_EDIT = "qwen_image_21_edit"
    ANIMA_REF_ADAPTER_V2_EDIT = "anima_ref_adapter_v2_edit"

    @classmethod
    def _missing_(cls, value):
        # Check against name (case-insensitive). str() so a non-string still compares.
        lowered = str(value).lower()
        for member in cls:
            if member.name.lower() == lowered:
                return member
        # Back-compat: old WAI ANIMA enum value
        if lowered in {"anime_wai_anima", "wai_anima"}:
            return cls.ANIMA_AESTHETIC
        # Back-compat: Z-Image Turbo was removed from /imagegen. Remembered slash
        # values and the old member name both land on the generate default.
        if lowered == "z_image_turbo_fp8":
            return DEFAULT_IMAGE_MODEL
        raise ValueError(f"{value} is not a valid {cls.__name__}")


DEFAULT_IMAGE_MODEL = Models.ONE_OBSESSION_ANIMA

EDIT_MODELS: frozenset[Models] = frozenset({
    Models.KREA2_IDENTITY_EDIT,
    Models.KREA2_GENERAL_EDIT,
    Models.FLUX3_KLEIN_EDIT,
    Models.QWEN_IMAGE_21_EDIT,
    Models.ANIMA_REF_ADAPTER_V2_EDIT,
})


def is_edit_model(model) -> bool:
    """True when ``model`` is an image-editing workflow model (requires a source image)."""
    if isinstance(model, Models):
        return model in EDIT_MODELS
    if isinstance(model, str):
        token = model.strip()
        if not token:
            return False
        try:
            return Models(token) in EDIT_MODELS
        except ValueError:
            return False
    return False


def _optional_guild_id(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


_WORKFLOW_SEED_MODULUS = 1 << 64


def _resolve_workflow_seed(image: Optional["ImageCreation"]) -> int:
    """Use ``image.requested_seed`` when set; otherwise pick a random 64-bit seed."""
    requested = getattr(image, "requested_seed", None)
    if isinstance(requested, int) and not isinstance(requested, bool):
        return requested % _WORKFLOW_SEED_MODULUS
    return random.getrandbits(64)


class ImageCreation:
    def __init__(
        self,
        prompt,
        model,
        interaction=None,
        negative_prompt="",
        use_default_negative=True,
        use_default_positive=True,
        nsfw: NsfwLevel = NsfwLevel.NOT_SPECIFIED,
        llm_prompt_enhance: bool = False,
        source_image_bytes: Optional[bytes] = None,
        source_image_filename: str = "discord_edit.png",
        edit_width: int = 1024,
        edit_height: int = 1024,
        retain_source: bool = False,
        caption_label: str = "",
        prompt_preset: str = "",
        prompt_details: str = "",
        halloween_frame: str = "",
        edit_strength: Optional[float] = None,
        result_future: Optional[asyncio.Future] = None,
        output_width: Optional[int] = None,
        output_height: Optional[int] = None,
        guild_id: Optional[int] = None,
        generation_settings: Optional[dict] = None,
        requested_seed: Optional[int] = None,
    ):
        self.interaction: discord.Interaction = interaction
        self.negative_prompt = negative_prompt
        self.use_default_negative = use_default_negative
        self.use_default_positive = use_default_positive
        self.prompt: str = prompt
        self.model: Models = model
        self.nsfw: NsfwLevel = nsfw
        # When True and the model supports it (Krea-family), run LLM prompt expansion first.
        self.llm_prompt_enhance: bool = bool(llm_prompt_enhance)
        # Img2img / Identity Edit: raw source image from Discord attachment.
        self.source_image_bytes: Optional[bytes] = source_image_bytes
        self.source_image_filename: str = source_image_filename or "discord_edit.png"
        # Output resolution for Identity Edit EmptySD3LatentImage (multiples of 64, ~1MP).
        self.edit_width: int = int(edit_width) if edit_width else 1024
        self.edit_height: int = int(edit_height) if edit_height else 1024
        # Identity Edit drops the upload after the result is built. Halloweenify keeps
        # the caller's avatar bytes so the result view can regenerate.
        self.retain_source: bool = bool(retain_source)
        # Public caption prefix, e.g. "**Halloweenify** (Vampire)". Empty uses the
        # model-based caption in the cog.
        self.caption_label: str = caption_label or ""
        # Prompt-details button. Empty for a plain /imagegen edit.
        self.prompt_preset: str = prompt_preset or ""
        self.prompt_details: str = prompt_details or ""
        # Local /halloweenify border drawn on the finished image. Empty skips it.
        self.halloween_frame: str = halloween_frame or ""
        # Identity-edit fidelity (Krea2 ref_boost). None leaves the workflow value.
        # Higher keeps more of the original. Not KSampler denoise: that sampler
        # starts from an empty latent, so a lower denoise would not keep the source.
        self.edit_strength: Optional[float] = None if edit_strength is None else float(edit_strength)
        # Background inbox jobs set this and leave interaction empty. The worker
        # delivers a BackgroundImage here and does not post a slash-command reply.
        self.result_future: Optional[asyncio.Future] = result_future
        # Optional pixel size for standard empty-latent nodes. None keeps the
        # workflow default. /imagegen leaves these unset.
        self.output_width: Optional[int] = None if output_width is None else int(output_width)
        self.output_height: Optional[int] = None if output_height is None else int(output_height)
        # Inbox jobs have no Interaction. 0 and junk are the same as missing.
        self.guild_id: Optional[int] = _optional_guild_id(guild_id)
        # Settings extracted from the exact workflow submitted to ComfyUI (seed, size, sampler, etc.).
        self.generation_settings: Optional[dict] = (
            dict(generation_settings) if isinstance(generation_settings, dict) else None
        )
        # Optional explicit workflow seed (0..2**64-1). None keeps random.getrandbits(64).
        self.requested_seed: Optional[int] = (
            requested_seed % _WORKFLOW_SEED_MODULUS
            if isinstance(requested_seed, int) and not isinstance(requested_seed, bool)
            else None
        )


class ComfyOutput:
    """Small wrapper to mimic diffusers output.images[0] interface."""

    def __init__(self, images: list[Image.Image]):
        self.images = images


class BackgroundImage:
    """PNG bytes, PIL image, and prompt metadata for a background job.

    Nothing here posts to Discord. ``positive``, ``negative``, and ``gen_time``
    feed the same prompt-details button as ``/imagegen``. Defaults keep older
    callers that only have bytes working.
    """

    def __init__(
        self,
        png_bytes: bytes,
        image: Image.Image,
        positive: str = "",
        negative: str = "",
        gen_time: float = 0,
    ):
        self.png_bytes = png_bytes
        self.image = image
        self.positive = "" if positive is None else str(positive)
        self.negative = "" if negative is None else str(negative)
        try:
            self.gen_time = float(0 if gen_time is None else gen_time)
        except (TypeError, ValueError):
            self.gen_time = 0.0


# Empty-latent nodes whose width/height inputs are the output size in pixels.
# Qwen-Image 2.1 has none (its size is a single "resolution" field). That graph
# keeps the workflow default.
_STANDARD_LATENT_CLASS_TYPES = frozenset({
    "EmptyLatentImage",
    "EmptySD3LatentImage",
    "EmptyFlux2LatentImage",
})


def apply_standard_latent_size(workflow: dict, image: ImageCreation) -> int:
    """Set width and height on standard empty-latent nodes.

    Returns how many nodes changed. Both dimensions must already be a sane
    multiple of 64. When the graph has no such node, this logs and changes
    nothing so the workflow default stands. Linked inputs are left alone.
    """
    width = getattr(image, "output_width", None)
    height = getattr(image, "output_height", None)
    if width is None and height is None:
        return 0
    if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int):
        log.info("output size ignored because width and height must both be integers; using the workflow default")
        return 0
    if width < 64 or height < 64 or width > 2048 or height > 2048 or width % 64 or height % 64:
        log.info(
            "output size %sx%s is outside the conservative latent range; using the workflow default",
            width,
            height,
        )
        return 0

    patched = 0
    for node in workflow.values():
        if not isinstance(node, dict):
            continue
        if node.get("class_type") not in _STANDARD_LATENT_CLASS_TYPES:
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        if "width" not in inputs or "height" not in inputs:
            continue
        if isinstance(inputs.get("width"), list) or isinstance(inputs.get("height"), list):
            continue
        inputs["width"] = width
        inputs["height"] = height
        patched += 1

    if patched == 0:
        model = getattr(image, "model", None)
        model_name = getattr(model, "value", None) or "?"
        log.info(
            "workflow for %s has no standard latent size node; using the workflow default",
            model_name,
        )
    return patched


class BaseComfyWorkflowModel:
    def __init__(self, name: Models, workflow_path: str, default_pos: str, default_neg: str, 
        comfy_host: str = comfy_client.DEFAULT_COMFY_HOST,
        comfy_port: int = comfy_client.DEFAULT_COMFY_PORT,
    ):
        self.name = name
        self.workflow_path = workflow_path
        self.default_pos = default_pos
        self.default_neg = default_neg
        self.comfy_host = comfy_host
        self.comfy_port = comfy_port
        
        self._ui_workflow_template: Optional[dict] = None   # ← new: keep original UI format
        self._api_workflow_template: Optional[dict] = None   # optional cache, but we won't use it
        self.log = log

    async def load_pipeline(self):
            if self._ui_workflow_template is not None:
                return

            def _load():
                with open(self.workflow_path, "r", encoding="utf-8") as f:
                    return json.load(f)

            raw_ui = await asyncio.to_thread(_load)
            self._ui_workflow_template = raw_ui
            
            self.log.info(f"Loaded UI workflow for {self.name} from {self.workflow_path}")

    def unload_pipeline(self):
        """Nothing heavy to unload for ComfyUI workflows; keep API shape for cog compatibility."""
        self._ui_workflow_template = None

    def _compose_prompts(self, image: ImageCreation) -> tuple[str, str]:
        default_negative = self.default_neg if image.use_default_negative else ""
        default_positive = self.default_pos if image.use_default_positive else ""

        positive_prompt = image.prompt
        if image.nsfw != NsfwLevel.NOT_SPECIFIED:
            positive_prompt += f", {image.nsfw}"
        if default_positive:
            positive_prompt = f"{positive_prompt}, {default_positive}" if positive_prompt else default_positive

        negative_prompt = image.negative_prompt or ""
        if default_negative:
            if negative_prompt:
                negative_prompt = f"{negative_prompt}, {default_negative}"
            else:
                negative_prompt = default_negative

        return positive_prompt, negative_prompt

    def _apply_prompts_to_workflow(
            self,
            workflow: dict,
            positive_prompt: str,
            negative_prompt: str,
            image: ImageCreation,
        ) -> dict:
            # Make a copy
            workflow = copy.deepcopy(workflow)

            # Patch positive (node 6 in your example)
            if "6" in workflow and workflow["6"].get("class_type") == "CLIPTextEncode":
                workflow["6"]["inputs"]["text"] = positive_prompt

            # Patch negative (node 7 in your example)
            if "7" in workflow and workflow["7"].get("class_type") == "CLIPTextEncode":
                workflow["7"]["inputs"]["text"] = negative_prompt

            # Randomize the seed (or honor an explicit requested_seed)
            if "3" in workflow and workflow["3"].get("class_type") == "KSampler":
                workflow["3"]["inputs"]["seed"] = _resolve_workflow_seed(image)

            apply_standard_latent_size(workflow, image)
            return workflow

    @to_thread
    def generate(self, image: ImageCreation):
        positive_prompt, negative_prompt = self._compose_prompts(image)

        # Get modified API prompt
        workflow_api = self._apply_prompts_to_workflow(
            workflow=self._ui_workflow_template,
            positive_prompt=positive_prompt,
            negative_prompt=negative_prompt,
            image=image,
        )

        gen_start = time.time()
        settings = extract_generation_settings(workflow_api)
        image.generation_settings = settings
        self.log.info(format_generation_log(self.name, positive_prompt, negative_prompt, settings))
        log.debug(f"Sending prompt to ComfyUI: {json.dumps(workflow_api, indent=1)}")
        result = comfy_client.post_prompt(
            prompt=workflow_api,
            host=self.comfy_host,
            port=self.comfy_port
        )
        prompt_id = result.get("prompt_id")

        image_infos: list = []
        images: list[Image.Image] = []
        try:
            try:
                image_infos = comfy_client.wait_for_result(
                    prompt_id, host=self.comfy_host, port=self.comfy_port
                )
            except TimeoutError as exc:
                # wait_for_result cancels the prompt before raising. Keep any
                # files it wrote so the privacy delete below can remove them.
                image_infos = list(getattr(exc, "image_infos", None) or [])
                raise
            for info in image_infos:
                data = comfy_client.get_image_bytes(
                    filename=info["filename"],
                    subfolder=info.get("subfolder", ""),
                    image_type=info.get("type", "output"),
                    host=self.comfy_host,
                    port=self.comfy_port,
                )
                img = Image.open(BytesIO(data))
                images.append(img.convert("RGB"))
        finally:
            # Privacy: do not retain generated files on the Comfy host.
            comfy_client.delete_media_files(image_infos)

        gen_time = time.time() - gen_start
        self.log.info(f"ComfyUI generation completed for prompt: {positive_prompt} in {gen_time:.2f} seconds")

        output = ComfyOutput(images=images)
        return output, positive_prompt, negative_prompt, gen_time


class ComfyWaiIllustriousModel(BaseComfyWorkflowModel):
    """ComfyUI workflow-backed WAI Illustrious SDXL model."""

    def __init__(self):
        super().__init__(
            name=Models.ANIME_WAI_ILLUSTRIOUS,
            workflow_path=WAI_ILLUSTRIOUS_WORKFLOW_PATH,
            default_pos=WAI_ILLUSTRIOUS_POSITIVE_PROMPT,
            default_neg=WAI_ILLUSTRIOUS_NEGATIVE_PROMPT,
        )


class ComfyAnimaAestheticModel(BaseComfyWorkflowModel):
    """Base Anima aesthetic v1.1 — diffusion-only + Qwen3 0.6B CLIP + Qwen-Image VAE."""

    def __init__(self):
        super().__init__(
            name=Models.ANIMA_AESTHETIC,
            workflow_path=ANIMA_AESTHETIC_WORKFLOW_PATH,
            default_pos=ANIMA_AESTHETIC_POSITIVE,
            default_neg=ANIMA_AESTHETIC_NEGATIVE,
        )


class ComfyOneObsessionIllustriousModel(BaseComfyWorkflowModel):
    """One Obsession v24 (Illustrious / SDXL full checkpoint: model+CLIP+VAE baked)."""

    def __init__(self):
        super().__init__(
            name=Models.ONE_OBSESSION_ILLUSTRIOUS,
            workflow_path=ONE_OBSESSION_ILLUSTRIOUS_WORKFLOW_PATH,
            default_pos=ONE_OBSESSION_ILLUSTRIOUS_POSITIVE,
            default_neg=ONE_OBSESSION_ILLUSTRIOUS_NEGATIVE,
        )


class ComfyOneObsessionAnimaModel(BaseComfyWorkflowModel):
    """One Obsession Anima v5.0 — One Obsession Anima v5 turbo.

    Diffusion-only Anima + Qwen3 0.6B CLIP + Qwen-Image VAE.
    """

    def __init__(self):
        super().__init__(
            name=Models.ONE_OBSESSION_ANIMA,
            workflow_path=ONE_OBSESSION_ANIMA_WORKFLOW_PATH,
            default_pos=ONE_OBSESSION_ANIMA_POSITIVE,
            default_neg=ONE_OBSESSION_ANIMA_NEGATIVE,
        )


class ComfyMossImageSftModel(BaseComfyWorkflowModel):
    """MOSS-Image SFT INT8 + OPD Fast-12 LoRA (12 steps, CFG 1, euler/normal).

    Plain-English prompts (empty default positive/negative); great for detailed
    backgrounds, scenes, and quoted text. Uses the official prompt upsampler
    (TextGenerateV2 node 41 with system prompt node 40, output linked to
    positive CLIPTextEncode node 6). KSampler is node 4 in the workflow.
    """

    def __init__(self):
        super().__init__(
            name=Models.MOSS_IMAGE_SFT,
            workflow_path=MOSS_IMAGE_SFT_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )

    def _apply_prompts_to_workflow(
        self,
        workflow: dict,
        positive_prompt: str,
        negative_prompt: str,
        image: ImageCreation,
    ) -> dict:
        workflow = super()._apply_prompts_to_workflow(
            workflow, positive_prompt, negative_prompt, image
        )
        seed = _resolve_workflow_seed(image)
        if "4" in workflow and workflow["4"].get("class_type") == "KSampler":
            workflow["4"]["inputs"]["seed"] = seed
        upsampler = workflow.get("41")
        if isinstance(upsampler, dict) and upsampler.get("class_type") == "TextGenerateV2":
            upsampler_inputs = upsampler.setdefault("inputs", {})
            upsampler_inputs["prompt"] = positive_prompt
            sampling_mode = upsampler_inputs.get("sampling_mode")
            if isinstance(sampling_mode, dict):
                sampling_mode["seed"] = seed
            else:
                upsampler_inputs["sampling_mode.seed"] = seed
            if "6" in workflow and workflow["6"].get("class_type") == "CLIPTextEncode":
                workflow["6"]["inputs"]["text"] = ["41", 0]
        return workflow


class ComfyAnimaGem29BV2Model(BaseComfyWorkflowModel):
    """Anima-Gem-2.9B v3 — pure 2D Pixiv-style anime (30 steps, CFG 4, er_sde/simple).

    Hybrid Danbooru tags + natural language sentences; no score_ tags.
    """

    def __init__(self):
        super().__init__(
            name=Models.ANIMA_GEM_29B_V2,
            workflow_path=ANIMA_GEM_29B_V2_WORKFLOW_PATH,
            default_pos=ANIMA_GEM_29B_V2_POSITIVE,
            default_neg=ANIMA_GEM_29B_V2_NEGATIVE,
        )


class ComfyAnima29BP1Turbo11Model(BaseComfyWorkflowModel):
    """Anima-2.9B-P1-Turbo1.1 INT8 — fast 8-step anime (CFG 1, euler/sgm_uniform).

    Hybrid Danbooru tags + natural language sentences; CFG 1 ignores negatives.
    """

    def __init__(self):
        super().__init__(
            name=Models.ANIMA_29B_P1_TURBO11,
            workflow_path=ANIMA_29B_P1_TURBO11_WORKFLOW_PATH,
            default_pos=ANIMA_29B_P1_TURBO11_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )


class ComfyKrea2TurboModel(BaseComfyWorkflowModel):
    """Krea 2 Turbo INT8 (native Comfy quant). CFG=1 distilled; no real negative.

    Default path is fast (no LLM). Optional llm_prompt_enhance uses TextGenerate on the Krea CLIP.
    """

    def __init__(self):
        super().__init__(
            name=Models.KREA2_TURBO,
            workflow_path=KREA2_TURBO_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )
        self.workflow_enhance_path = KREA2_TURBO_ENHANCE_WORKFLOW_PATH
        self._enhance_workflow_template: Optional[dict] = None

    async def load_pipeline(self):
        await super().load_pipeline()
        if self._enhance_workflow_template is not None:
            return

        def _load():
            with open(self.workflow_enhance_path, "r", encoding="utf-8") as f:
                return json.load(f)

        self._enhance_workflow_template = await asyncio.to_thread(_load)
        self.log.info(
            f"Loaded enhance workflow for {self.name} from {self.workflow_enhance_path}"
        )

    def unload_pipeline(self):
        super().unload_pipeline()
        self._enhance_workflow_template = None

    def _apply_prompts_to_workflow(
            self,
            workflow: dict,
            positive_prompt: str,
            negative_prompt: str,
            image: ImageCreation,
        ) -> dict:
        workflow = copy.deepcopy(workflow)
        seed = _resolve_workflow_seed(image)

        if image.llm_prompt_enhance:
            # Node 16 = TextGenerate; CLIP encode reads its string output via link.
            if "16" in workflow and workflow["16"].get("class_type") == "TextGenerate":
                enhance_prompt = f"{KREA2_LLM_ENHANCE_SYSTEM_PROMPT}{positive_prompt}"
                workflow["16"]["inputs"]["prompt"] = enhance_prompt
                sm = workflow["16"]["inputs"].get("sampling_mode")
                if isinstance(sm, dict):
                    sm["seed"] = seed
            # Do not overwrite node 6 text (it is linked to TextGenerate output).
        else:
            if "6" in workflow and workflow["6"].get("class_type") == "CLIPTextEncode":
                # Only set plain string when not linked to another node.
                text_in = workflow["6"]["inputs"].get("text")
                if not isinstance(text_in, list):
                    workflow["6"]["inputs"]["text"] = positive_prompt

        if "3" in workflow and workflow["3"].get("class_type") == "KSampler":
            workflow["3"]["inputs"]["seed"] = seed

        apply_standard_latent_size(workflow, image)
        return workflow

    @to_thread
    def generate(self, image: ImageCreation):
        positive_prompt, negative_prompt = self._compose_prompts(image)

        if image.llm_prompt_enhance:
            if self._enhance_workflow_template is None:
                raise RuntimeError("Krea enhance workflow not loaded; call load_pipeline first")
            template = self._enhance_workflow_template
            self.log.info("Krea2 generation with LLM prompt enhance enabled")
        else:
            if self._ui_workflow_template is None:
                raise RuntimeError("Krea workflow not loaded; call load_pipeline first")
            template = self._ui_workflow_template

        workflow_api = self._apply_prompts_to_workflow(
            workflow=template,
            positive_prompt=positive_prompt,
            negative_prompt=negative_prompt,
            image=image,
        )

        gen_start = time.time()
        settings = extract_generation_settings(workflow_api)
        image.generation_settings = settings
        self.log.info(format_generation_log(self.name, positive_prompt, negative_prompt, settings))
        log.debug(f"Sending prompt to ComfyUI: {json.dumps(workflow_api, indent=1)}")
        result = comfy_client.post_prompt(
            prompt=workflow_api,
            host=self.comfy_host,
            port=self.comfy_port,
        )
        prompt_id = result.get("prompt_id")

        # LLM TextGenerate can take several minutes; sampling is shorter.
        wait_timeout = 1800.0 if image.llm_prompt_enhance else 600.0
        image_infos: list = []
        images: list[Image.Image] = []
        try:
            try:
                image_infos = comfy_client.wait_for_result(
                    prompt_id,
                    host=self.comfy_host,
                    port=self.comfy_port,
                    timeout_sec=wait_timeout,
                )
            except TimeoutError as exc:
                # Cancelled inside wait_for_result. Delete leftovers below.
                image_infos = list(getattr(exc, "image_infos", None) or [])
                raise
            for info in image_infos:
                data = comfy_client.get_image_bytes(
                    filename=info["filename"],
                    subfolder=info.get("subfolder", ""),
                    image_type=info.get("type", "output"),
                    host=self.comfy_host,
                    port=self.comfy_port,
                )
                img = Image.open(BytesIO(data))
                images.append(img.convert("RGB"))
        finally:
            # Privacy: do not retain generated files on the Comfy host.
            comfy_client.delete_media_files(image_infos)

        gen_time = time.time() - gen_start
        enhance_note = " (llm_prompt_enhance)" if image.llm_prompt_enhance else ""
        self.log.info(
            f"ComfyUI generation completed for prompt: {positive_prompt}{enhance_note} "
            f"in {gen_time:.2f} seconds"
        )

        return ComfyOutput(images), positive_prompt, negative_prompt, gen_time


class ComfyRedCraftModel(ComfyKrea2TurboModel):
    """RedCraft 2.3 INT8/INT4/FP8 Krea2 fine-tune (same graph as Krea 2 Turbo).

    CFG=1 distilled; optional llm_prompt_enhance via TextGenerate.
    Weights: redcraft23INT8INT4FP8_30Krea2.safetensors in diffusion_models.
    """

    def __init__(self):
        BaseComfyWorkflowModel.__init__(
            self,
            name=Models.REDCRAFT,
            workflow_path=REDCRAFT_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )
        self.workflow_enhance_path = REDCRAFT_ENHANCE_WORKFLOW_PATH
        self._enhance_workflow_template: Optional[dict] = None


class ComfyFlux3KleinInt8Model(BaseComfyWorkflowModel):
    """FLUX 3 Klein distilled INT8 text-to-image (natural-language captions).

    Official distilled path: 16 steps, cfg 1. The optional official 9B prompt
    upsampler is omitted so the INT8 model fits in 8 GB VRAM.
    """

    def __init__(self):
        super().__init__(
            name=Models.FLUX3_KLEIN_INT8,
            workflow_path=KLEIN_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )


class ComfyQwenImage21Model(BaseComfyWorkflowModel):
    """Official Comfy-Org Qwen-Image-2.1 turbo INT8 text-to-image.

    8 steps, cfg 1, euler/simple. TextEncodeQwenImage21 plus optional
    QwenImage21Cache. CLIP type qwen_image, qwen3vl_8b_w4a8 encoder,
    qwen_image_2.1 VAE. No 9B prompt enhancer. Sized to fit 8 GB VRAM.
    Natural-language captions (empty default positive and negative).
    """

    def __init__(self):
        super().__init__(
            name=Models.QWEN_IMAGE_21,
            workflow_path=QWEN_IMAGE_21_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )

    def _apply_prompts_to_workflow(
        self,
        workflow: dict,
        positive_prompt: str,
        negative_prompt: str,
        image: ImageCreation,
    ) -> dict:
        # This graph has no CLIPTextEncode nodes 6/7. Patch TextEncodeQwenImage21
        # and leave the caller's dict unchanged.
        workflow = copy.deepcopy(workflow)
        for node in workflow.values():
            if not isinstance(node, dict):
                continue
            if node.get("class_type") != "TextEncodeQwenImage21":
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                inputs = {}
                node["inputs"] = inputs
            inputs["prompt"] = positive_prompt
            inputs["negative_prompt"] = negative_prompt

        sampler = workflow.get("3")
        if isinstance(sampler, dict) and sampler.get("class_type") == "KSampler":
            sampler_inputs = sampler.get("inputs")
            if not isinstance(sampler_inputs, dict):
                sampler_inputs = {}
                sampler["inputs"] = sampler_inputs
            sampler_inputs["seed"] = _resolve_workflow_seed(image)

        apply_standard_latent_size(workflow, image)
        return workflow


class ComfyLustifyKrea2Model(BaseComfyWorkflowModel):
    """LUSTIFY! v10 (Krea 2) Turbo INT8 convrot, NSFW photoreal checkpoint on the Krea 2 Turbo stack.

    8 steps, cfg 1, euler/simple. Reuses qwen3vl_4b_fp8_scaled + qwen_image_vae.
    Fits 8 GB VRAM (smoke-tested). Natural-language captions (empty default positive
    and negative).
    """

    def __init__(self):
        super().__init__(
            name=Models.LUSTIFY,
            workflow_path=LUSTIFY_KREA2_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )


def _clamp_krea2_edit_dimensions(width: int, height: int) -> tuple[int, int]:
    """Clamp Krea 2 edit dimensions to multiples of 64 within the hard 2 MP cap."""
    w = max(64, (int(width) // 64) * 64)
    h = max(64, (int(height) // 64) * 64)
    if w * h > KREA2_EDIT_MAX_PIXELS:
        scale = (KREA2_EDIT_MAX_PIXELS / (w * h)) ** 0.5
        w = max(64, int(w * scale) // 64 * 64)
        h = max(64, int(h * scale) // 64 * 64)
    while w * h > KREA2_EDIT_MAX_PIXELS and (w > 64 or h > 64):
        if w >= h and w > 64:
            w = max(64, min(w - 64, (KREA2_EDIT_MAX_PIXELS // h) // 64 * 64))
        elif h > 64:
            h = max(64, min(h - 64, (KREA2_EDIT_MAX_PIXELS // w) // 64 * 64))
        else:
            break
    return w, h


def _downscale_image_bytes_to_max_pixels(
    data: bytes,
    max_pixels: int = KREA2_EDIT_MAX_PIXELS,
) -> bytes:
    """Downscale encoded image bytes to multiples of 64 within ``max_pixels``.

    Leaves images already within ``max_pixels`` (and unreadable stub bytes)
    untouched.
    """
    if not data:
        return data
    try:
        with Image.open(BytesIO(data)) as im:
            w, h = im.size
            if w * h <= max_pixels:
                return data
            new_w, new_h = _clamp_krea2_edit_dimensions(w, h)
            resized = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
            out = BytesIO()
            resized.save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return data


def _enforce_krea2_edit_pixel_cap(workflow: dict) -> None:
    """Enforce the hard <= 2,000,000 pixel cap on all standard empty-latent nodes."""
    for node in _workflow_nodes(workflow):
        if _node_bypassed(node):
            continue
        if _node_class(node) not in _STANDARD_LATENT_CLASS_TYPES:
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        raw_w = _plain_int(inputs.get("width"))
        raw_h = _plain_int(inputs.get("height"))
        if raw_w is None or raw_h is None:
            continue
        if raw_w * raw_h > KREA2_EDIT_MAX_PIXELS or raw_w < 64 or raw_h < 64 or raw_w % 64 or raw_h % 64:
            capped_w, capped_h = _clamp_krea2_edit_dimensions(raw_w, raw_h)
            inputs["width"] = capped_w
            inputs["height"] = capped_h


def validate_krea2_edit_lora_stack(workflow: dict) -> None:
    """Reject unsafe stacking of Krea 2 Identity + General edit LoRAs.

    Inspects active (non-bypassed) ``LoraLoader`` and ``LoraLoaderModelOnly``
    nodes. Single-LoRA workflows at 1.0 are valid. If both
    ``krea2_identity_edit_v2`` and ``krea2_general_edit_v2`` are active in the
    same workflow, either ``strength_model > 0.65`` raises ``ValueError``
    (never allow 1.0 + 1.0 stacking; blended mode must stay <= 0.6 each).
    """
    if not isinstance(workflow, dict):
        return
    identity_strength: float | None = None
    general_strength: float | None = None
    for node in _workflow_nodes(workflow):
        if _node_bypassed(node):
            continue
        if _node_class(node) not in _LORA_LOADER_TYPES:
            continue
        inputs = _node_inputs(node)
        stem = (_lora_stem(inputs.get("lora_name")) or "").lower()
        if stem not in {_KREA2_IDENTITY_LORA_STEM, _KREA2_GENERAL_LORA_STEM}:
            continue
        strength = _numeric_cfg(inputs.get("strength_model"))
        if strength is None:
            strength = 1.0
        if strength <= 0.0:
            continue
        if stem == _KREA2_IDENTITY_LORA_STEM:
            identity_strength = max(identity_strength or 0.0, strength)
        else:
            general_strength = max(general_strength or 0.0, strength)

    if identity_strength is not None and general_strength is not None:
        if (
            identity_strength > KREA2_EDIT_LORA_STACK_MAX_STRENGTH
            or general_strength > KREA2_EDIT_LORA_STACK_MAX_STRENGTH
        ):
            raise ValueError(
                "Unsafe Krea 2 edit LoRA stack: krea2_identity_edit_v2 "
                f"(strength_model={identity_strength}) and krea2_general_edit_v2 "
                f"(strength_model={general_strength}) cannot be stacked above "
                f"{KREA2_EDIT_LORA_STACK_MAX_STRENGTH:.2f} each (use <= 0.6 each for blended mode)."
            )


def _is_local_comfy_host(host: str | None) -> bool:
    if not host:
        return True
    return str(host).strip().lower() in _LOCAL_COMFY_HOSTS


def _resolve_local_path(path: str | Path) -> Path:
    direct = Path(path)
    if direct.is_absolute() or direct.exists():
        return direct
    root = Path(__file__).resolve().parents[2]
    parts = direct.parts
    if parts and parts[0] == ".":
        parts = parts[1:]
    return root.joinpath(*parts)


def resolve_comfy_loras_dirs(loras_dir: Path | str | None = None) -> list[Path]:
    """Return local ComfyUI loras directories to verify workflow LoRA files against."""
    if loras_dir is not None:
        return [Path(loras_dir)]
    if COMFY_LORAS_DIR != _DEFAULT_COMFY_LORAS_DIR:
        return [_resolve_local_path(COMFY_LORAS_DIR)]
    candidates: list[Path] = []
    primary = _resolve_local_path(COMFY_LORAS_DIR)
    if primary.is_dir():
        candidates.append(primary)
    try:
        root_loras = Path(comfy_client.default_comfy_root()) / "models" / "loras"
        if root_loras.is_dir() and root_loras.resolve() not in {p.resolve() for p in candidates}:
            candidates.append(root_loras)
    except Exception:
        pass
    return candidates


def verify_workflow_loras_exist(
    workflow: dict,
    *,
    comfy_host: str | None = None,
    loras_dir: Path | str | None = None,
) -> None:
    """Verify active workflow LoRA files exist in local ComfyUI's loras directory.

    Skips the check when targeting a non-local ComfyUI host (unless ``loras_dir``
    is explicitly passed) or when no local loras directory is present on disk.
    Raises ``RuntimeError`` with a clear message if an active LoRA file is missing.
    """
    if not isinstance(workflow, dict):
        return
    if loras_dir is None and not _is_local_comfy_host(comfy_host):
        return

    active_loras: list[str] = []
    for node in _workflow_nodes(workflow):
        if _node_bypassed(node):
            continue
        if _node_class(node) not in _LORA_LOADER_TYPES:
            continue
        lora_name = _node_inputs(node).get("lora_name")
        if isinstance(lora_name, str) and lora_name.strip():
            active_loras.append(lora_name.strip())

    if not active_loras:
        return

    search_dirs = resolve_comfy_loras_dirs(loras_dir)
    if not search_dirs:
        return

    for lora_name in active_loras:
        rel_parts = [
            part for part in PurePosixPath(lora_name.replace("\\", "/")).parts
            if part not in {"", "."}
        ]
        if not rel_parts:
            continue
        rel_path = Path(*rel_parts)
        if not any((base / rel_path).is_file() for base in search_dirs):
            searched = ", ".join(str(base) for base in search_dirs)
            raise RuntimeError(
                f"Missing required LoRA file '{lora_name}' in ComfyUI loras directory ({searched}). "
                "Download or install the LoRA before running this edit model."
            )


def _has_non_opaque_alpha(img: Image.Image) -> bool:
    """True when ``img`` carries an alpha channel with at least one non-opaque pixel."""
    if "A" in img.getbands():
        lo, _hi = img.getchannel("A").getextrema()
        return lo < 255
    if img.mode == "P" and "transparency" in img.info:
        rgba = img.convert("RGBA")
        lo, _hi = rgba.getchannel("A").getextrema()
        return lo < 255
    return False


class _BaseComfyEditWorkflowModel(BaseComfyWorkflowModel):
    """Shared ephemeral-upload and privacy-cleanup flow for image-editing models."""

    _log_label: str = "Image Edit"

    def _validate_before_submit(self, workflow_api: dict) -> None:
        return None

    def _prepare_upload_bytes(self, image: ImageCreation, workflow_api: dict) -> bytes:
        return image.source_image_bytes

    def _decode_output_image(self, data: bytes) -> Image.Image:
        img = Image.open(BytesIO(data))
        return img.convert("RGB")

    def _patch_load_image_nodes(self, workflow_api: dict, load_name: str) -> None:
        patched = False
        if "72" in workflow_api and isinstance(workflow_api["72"], dict) and workflow_api["72"].get("class_type") == "LoadImage":
            workflow_api["72"].setdefault("inputs", {})["image"] = load_name
            patched = True
        if not patched:
            for node in workflow_api.values():
                if isinstance(node, dict) and node.get("class_type") == "LoadImage":
                    node.setdefault("inputs", {})["image"] = load_name

    @to_thread
    def generate(self, image: ImageCreation):
        if not image.source_image_bytes:
            raise RuntimeError(f"{self._log_label} requires a source image attachment")

        if self._ui_workflow_template is None:
            raise RuntimeError(f"{self._log_label} workflow not loaded; call load_pipeline first")

        # Instruction only — do not append default quality tags for edit models.
        instruction = (image.prompt or "").strip()
        if image.nsfw != NsfwLevel.NOT_SPECIFIED:
            instruction = f"{instruction}, {image.nsfw}" if instruction else str(image.nsfw)

        workflow_api = self._apply_prompts_to_workflow(
            workflow=self._ui_workflow_template,
            positive_prompt=instruction,
            negative_prompt="",
            image=image,
        )
        self._validate_before_submit(workflow_api)

        # Unique temp name so we can delete only this upload (privacy).
        upload_meta: Optional[dict] = None
        image_infos: list = []
        unique_name = f"bot_edit_{uuid.uuid4().hex}.png"

        try:
            upload_bytes = self._prepare_upload_bytes(image, workflow_api)
            upload_meta = comfy_client.upload_image(
                upload_bytes,
                filename=unique_name,
                host=self.comfy_host,
                port=self.comfy_port,
            )
            load_name = upload_meta["load_name"]
            self._patch_load_image_nodes(workflow_api, load_name)

            gen_start = time.time()
            settings = extract_generation_settings(workflow_api)
            image.generation_settings = settings
            self.log.info(format_generation_log(self.name, instruction, "", settings))
            self.log.info(
                "%s: instruction=%r size=%sx%s (upload ephemeral)",
                self._log_label,
                instruction[:120],
                image.edit_width,
                image.edit_height,
            )
            result = comfy_client.post_prompt(
                prompt=workflow_api,
                host=self.comfy_host,
                port=self.comfy_port,
            )
            prompt_id = result.get("prompt_id")
            try:
                image_infos = comfy_client.wait_for_result(
                    prompt_id,
                    host=self.comfy_host,
                    port=self.comfy_port,
                    timeout_sec=600.0,
                )
            except TimeoutError as exc:
                # The wait interrupts or deletes the prompt and lets it leave
                # the queue before raising. The input delete in finally runs
                # only after that, and removes any output the cancel left behind.
                image_infos = list(getattr(exc, "image_infos", None) or [])
                raise
            images: list[Image.Image] = []
            for info in image_infos:
                data = comfy_client.get_image_bytes(
                    filename=info["filename"],
                    subfolder=info.get("subfolder", ""),
                    image_type=info.get("type", "output"),
                    host=self.comfy_host,
                    port=self.comfy_port,
                )
                images.append(self._decode_output_image(data))

            gen_time = time.time() - gen_start
            self.log.info(
                "%s completed for instruction: %s in %.2f seconds",
                self._log_label,
                instruction,
                gen_time,
            )
            return ComfyOutput(images), instruction, "", gen_time
        finally:
            # Privacy: never leave user upload or Comfy outputs on disk.
            # On timeout, wait_for_result has already cancelled the prompt.
            if upload_meta:
                comfy_client.delete_media_file(
                    upload_meta.get("name") or unique_name,
                    subfolder=upload_meta.get("subfolder", "") or "",
                    image_type=upload_meta.get("type") or "input",
                )
            if image_infos:
                comfy_client.delete_media_files(image_infos)


class _BaseComfyKrea2EditModel(_BaseComfyEditWorkflowModel):
    """Shared Krea 2 v2.0 edit workflow patching, LoRA safety, and 2 MP cap."""

    def _apply_prompts_to_workflow(
        self,
        workflow: dict,
        positive_prompt: str,
        negative_prompt: str,
        image: ImageCreation,
    ) -> dict:
        workflow = copy.deepcopy(workflow)
        validate_krea2_edit_lora_stack(workflow)
        seed = _resolve_workflow_seed(image)

        # Positive instruction (node 84)
        if "84" in workflow and workflow["84"].get("class_type") == "Krea2EditGroundedEncode":
            workflow["84"]["inputs"]["prompt"] = positive_prompt or ""

        # Negative stays empty for Turbo CFG 1 (trained unconditional)
        if "85" in workflow and workflow["85"].get("class_type") == "Krea2EditGroundedEncode":
            workflow["85"]["inputs"]["prompt"] = negative_prompt or ""

        if "53" in workflow and workflow["53"].get("class_type") == "KSampler":
            workflow["53"]["inputs"]["seed"] = seed

        # ref_boost is the preservation dial. Leave denoise and cfg on the
        # workflow defaults: denoise 1 fills the empty latent, cfg 1 is Turbo.
        strength = getattr(image, "edit_strength", None)
        if (
            strength is not None
            and "79" in workflow
            and workflow["79"].get("class_type") == "Krea2EditModelPatch"
        ):
            workflow["79"]["inputs"]["ref_boost"] = float(strength)

        for node in _workflow_nodes(workflow):
            if _node_bypassed(node):
                continue
            if _node_class(node) == "Krea2EfficientEdit":
                node_inputs = node.setdefault("inputs", {})
                node_inputs["seed"] = seed
                if strength is not None:
                    node_inputs["ref_boost"] = float(strength)

        # Output resolution (clamped to <= 2 MP for Krea 2 edit training range)
        if "82" in workflow and workflow["82"].get("class_type") == "EmptySD3LatentImage":
            w, h = _clamp_krea2_edit_dimensions(image.edit_width, image.edit_height)
            workflow["82"]["inputs"]["width"] = w
            workflow["82"]["inputs"]["height"] = h

        apply_standard_latent_size(workflow, image)
        # Re-enforce the hard <= 2,000,000 pixel cap after explicit output_width/output_height.
        _enforce_krea2_edit_pixel_cap(workflow)
        return workflow

    def _prepare_upload_bytes(self, image: ImageCreation, workflow_api: dict) -> bytes:
        has_efficient = any(
            not _node_bypassed(node) and _node_class(node) == "Krea2EfficientEdit"
            for node in _workflow_nodes(workflow_api)
        )
        if has_efficient and image.source_image_bytes:
            return _downscale_image_bytes_to_max_pixels(image.source_image_bytes)
        return image.source_image_bytes

    def _validate_before_submit(self, workflow_api: dict) -> None:
        validate_krea2_edit_lora_stack(workflow_api)
        verify_workflow_loras_exist(workflow_api, comfy_host=self.comfy_host)


class ComfyKrea2IdentityEditModel(_BaseComfyKrea2EditModel):
    """Krea 2 Identity Edit LoRA — instruction edit with source image.

    Requires custom nodes: comfyui-krea2edit v2.0.0 (Krea2EditModelPatch + GroundedEncode).
    Turbo path: 8 steps, CFG 1, LoRA v2.0 @ strength 1.0, ref_boost 2.
    ``ImageCreation.edit_strength``, when set, replaces ref_boost. Halloweenify
    sets a higher value so every costume keeps more of the original. KSampler
    denoise stays 1: the latent is empty, and lowering it would not keep the source.
    """

    _log_label = "Krea2 Identity Edit"

    def __init__(self):
        super().__init__(
            name=Models.KREA2_IDENTITY_EDIT,
            workflow_path=KREA2_IDENTITY_EDIT_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )


class ComfyKrea2GeneralEditModel(_BaseComfyKrea2EditModel):
    """Krea 2 General Edit LoRA v2 — objects, scenes, and restyle edits.

    Uses ``Krea2EfficientEdit`` (crop-and-stitch efficient editing with
    ``krea2_general_edit_v2.safetensors`` at strength 1.0 and default
    ``ref_boost=1.4``) for faster local edits that preserve untouched pixels,
    auto-falling back to full frame for global edits.
    """

    _log_label = "Krea2 General Edit"

    def __init__(self):
        super().__init__(
            name=Models.KREA2_GENERAL_EDIT,
            workflow_path=KREA2_GENERAL_EDIT_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )


class ComfyFlux3KleinEditModel(_BaseComfyEditWorkflowModel):
    """FLUX 3 Image Klein distilled INT8 native image edit (ReferenceMultiLatent).

    16 steps, CFG 1, euler/simple, zeroed negative conditioning, ephemeral upload
    and privacy cleanup.
    """

    _log_label = "FLUX 3 Klein Edit"

    def __init__(self):
        super().__init__(
            name=Models.FLUX3_KLEIN_EDIT,
            workflow_path=FLUX3_KLEIN_EDIT_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )

    def _apply_prompts_to_workflow(
        self,
        workflow: dict,
        positive_prompt: str,
        negative_prompt: str,
        image: ImageCreation,
    ) -> dict:
        workflow = copy.deepcopy(workflow)
        seed = _resolve_workflow_seed(image)

        if "6" in workflow and workflow["6"].get("class_type") == "CLIPTextEncode":
            workflow["6"]["inputs"]["text"] = positive_prompt or ""
        else:
            for node in workflow.values():
                if isinstance(node, dict) and node.get("class_type") == "CLIPTextEncode":
                    inputs = node.setdefault("inputs", {})
                    if not isinstance(inputs.get("text"), list):
                        inputs["text"] = positive_prompt or ""
                        break

        if "3" in workflow and workflow["3"].get("class_type") == "KSampler":
            workflow["3"]["inputs"]["seed"] = seed
        else:
            for node in workflow.values():
                if isinstance(node, dict) and node.get("class_type") == "KSampler":
                    node.setdefault("inputs", {})["seed"] = seed
                    break

        apply_standard_latent_size(workflow, image)
        return workflow


class ComfyQwenImage21EditModel(_BaseComfyEditWorkflowModel):
    """Qwen-Image 2.1 Turbo INT8 native image edit (text / restore / cutout).

    8 steps, CFG 1, euler/simple, TextEncodeQwenImage21 + QwenImage21Cache.
    Preserves RGBA alpha channel when ComfyUI returns a 4-channel transparent PNG
    (for native cutouts / background removal), converting opaque images to RGB.
    """

    _log_label = "Qwen-Image 2.1 Edit"

    def __init__(self):
        super().__init__(
            name=Models.QWEN_IMAGE_21_EDIT,
            workflow_path=QWEN_IMAGE_21_EDIT_WORKFLOW_PATH,
            default_pos=NO_DEFAULT_POSITIVE,
            default_neg=NO_DEFAULT_NEGATIVE,
        )

    def _apply_prompts_to_workflow(
        self,
        workflow: dict,
        positive_prompt: str,
        negative_prompt: str,
        image: ImageCreation,
    ) -> dict:
        workflow = copy.deepcopy(workflow)
        for node in workflow.values():
            if not isinstance(node, dict):
                continue
            if node.get("class_type") != "TextEncodeQwenImage21":
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                inputs = {}
                node["inputs"] = inputs
            inputs["prompt"] = positive_prompt or ""
            inputs["negative_prompt"] = negative_prompt or ""

        sampler = workflow.get("3")
        if isinstance(sampler, dict) and sampler.get("class_type") == "KSampler":
            sampler_inputs = sampler.get("inputs")
            if not isinstance(sampler_inputs, dict):
                sampler_inputs = {}
                sampler["inputs"] = sampler_inputs
            sampler_inputs["seed"] = _resolve_workflow_seed(image)
        else:
            for node in workflow.values():
                if isinstance(node, dict) and node.get("class_type") == "KSampler":
                    node.setdefault("inputs", {})["seed"] = _resolve_workflow_seed(image)
                    break

        apply_standard_latent_size(workflow, image)
        return workflow

    def _decode_output_image(self, data: bytes) -> Image.Image:
        img = Image.open(BytesIO(data))
        if _has_non_opaque_alpha(img):
            return img.convert("RGBA")
        return img.convert("RGB")


class ComfyAnimaRefAdapterV2EditModel(_BaseComfyEditWorkflowModel):
    """Anima-Ref-Adapter v2 (r64) character restage edit on Anima base v1.0 + turbo LoRA.

    10 steps, CFG 1.0, er_sde/simple, fixed 832x1216 portrait output (workflow default).
    Treats the user's instruction as the scene prompt and prepends quality tags unless
    already prefixed with ``masterpiece``. Uses LoadImage node 72 with ephemeral cleanup.
    """

    _log_label = "Anima Ref Adapter v2 Edit"

    def __init__(self):
        super().__init__(
            name=Models.ANIMA_REF_ADAPTER_V2_EDIT,
            workflow_path=ANIMA_REF_ADAPTER_V2_EDIT_WORKFLOW_PATH,
            default_pos=ANIMA_REF_ADAPTER_V2_EDIT_POSITIVE_PREFIX,
            default_neg=ANIMA_REF_ADAPTER_V2_EDIT_NEGATIVE,
        )

    def _apply_prompts_to_workflow(
        self,
        workflow: dict,
        positive_prompt: str,
        negative_prompt: str,
        image: ImageCreation,
    ) -> dict:
        workflow = copy.deepcopy(workflow)
        seed = _resolve_workflow_seed(image)

        scene_prompt = (positive_prompt or "").strip()
        if not scene_prompt:
            full_positive = ANIMA_REF_ADAPTER_V2_EDIT_POSITIVE_PREFIX
        elif scene_prompt.lower().startswith("masterpiece"):
            full_positive = scene_prompt
        else:
            full_positive = f"{ANIMA_REF_ADAPTER_V2_EDIT_POSITIVE_PREFIX} {scene_prompt}"

        if "6" in workflow and workflow["6"].get("class_type") == "CLIPTextEncode":
            workflow["6"]["inputs"]["text"] = full_positive
        else:
            for node in workflow.values():
                if isinstance(node, dict) and node.get("class_type") == "CLIPTextEncode":
                    inputs = node.setdefault("inputs", {})
                    if not isinstance(inputs.get("text"), list):
                        inputs["text"] = full_positive
                        break

        if "7" in workflow and workflow["7"].get("class_type") == "CLIPTextEncode":
            workflow["7"]["inputs"]["text"] = ANIMA_REF_ADAPTER_V2_EDIT_NEGATIVE

        if "3" in workflow and workflow["3"].get("class_type") == "KSampler":
            workflow["3"]["inputs"]["seed"] = seed
        else:
            for node in workflow.values():
                if isinstance(node, dict) and node.get("class_type") == "KSampler":
                    node.setdefault("inputs", {})["seed"] = seed
                    break

        apply_standard_latent_size(workflow, image)
        return workflow


# Sampler and LoRA nodes read for weekly stats. Values that are links, or
# that disagree across nodes, are left unknown instead of guessed.
_PRIMARY_SAMPLER_TYPES = frozenset({"KSampler", "KSamplerAdvanced", "Krea2EfficientEdit"})
_SAMPLER_SELECT_TYPES = frozenset({"KSamplerSelect"})
_STEP_SOURCE_TYPES = frozenset({"BasicScheduler"})
_LORA_LOADER_TYPES = frozenset({"LoraLoader", "LoraLoaderModelOnly"})


def workflow_path_for(model, *, enhance: bool = False) -> str | None:
    """API workflow file the model actually submits. None when the model is unknown."""
    if model == Models.KREA2_TURBO:
        return KREA2_TURBO_ENHANCE_WORKFLOW_PATH if enhance else KREA2_TURBO_WORKFLOW_PATH
    if model == Models.REDCRAFT:
        return REDCRAFT_ENHANCE_WORKFLOW_PATH if enhance else REDCRAFT_WORKFLOW_PATH
    return {
        Models.ANIME_WAI_ILLUSTRIOUS: WAI_ILLUSTRIOUS_WORKFLOW_PATH,
        Models.ANIMA_AESTHETIC: ANIMA_AESTHETIC_WORKFLOW_PATH,
        Models.ONE_OBSESSION_ILLUSTRIOUS: ONE_OBSESSION_ILLUSTRIOUS_WORKFLOW_PATH,
        Models.ONE_OBSESSION_ANIMA: ONE_OBSESSION_ANIMA_WORKFLOW_PATH,
        Models.MOSS_IMAGE_SFT: MOSS_IMAGE_SFT_WORKFLOW_PATH,
        Models.ANIMA_GEM_29B_V2: ANIMA_GEM_29B_V2_WORKFLOW_PATH,
        Models.ANIMA_29B_P1_TURBO11: ANIMA_29B_P1_TURBO11_WORKFLOW_PATH,
        Models.FLUX3_KLEIN_INT8: KLEIN_WORKFLOW_PATH,
        Models.QWEN_IMAGE_21: QWEN_IMAGE_21_WORKFLOW_PATH,
        Models.LUSTIFY: LUSTIFY_KREA2_WORKFLOW_PATH,
        Models.KREA2_IDENTITY_EDIT: KREA2_IDENTITY_EDIT_WORKFLOW_PATH,
        Models.KREA2_GENERAL_EDIT: KREA2_GENERAL_EDIT_WORKFLOW_PATH,
        Models.FLUX3_KLEIN_EDIT: FLUX3_KLEIN_EDIT_WORKFLOW_PATH,
        Models.QWEN_IMAGE_21_EDIT: QWEN_IMAGE_21_EDIT_WORKFLOW_PATH,
        Models.ANIMA_REF_ADAPTER_V2_EDIT: ANIMA_REF_ADAPTER_V2_EDIT_WORKFLOW_PATH,
    }.get(model)


def _resolve_workflow_path(path: str) -> Path:
    direct = Path(path)
    if direct.is_file():
        return direct
    root = Path(__file__).resolve().parents[2]
    parts = Path(path).parts
    if parts and parts[0] == ".":
        parts = parts[1:]
    return root.joinpath(*parts)


def _workflow_nodes(workflow: dict):
    if not isinstance(workflow, dict):
        return
    nodes = workflow.get("nodes")
    ui_shape = isinstance(nodes, list) and any(
        isinstance(node, dict) and node.get("type") and not node.get("class_type") for node in nodes
    )
    if ui_shape:
        for node in nodes:
            if isinstance(node, dict):
                yield node
        return
    for node in workflow.values():
        if isinstance(node, dict) and (node.get("class_type") or node.get("type")):
            yield node


def _node_class(node: dict) -> str:
    return str(node.get("class_type") or node.get("type") or "")


def _node_inputs(node: dict) -> dict:
    inputs = node.get("inputs")
    return inputs if isinstance(inputs, dict) else {}


def _node_bypassed(node: dict) -> bool:
    # ComfyUI mode 4 is bypass. Bypassed loaders are not part of the prompt.
    return node.get("mode") in {4, "4"}


def _step_count(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _sampler_name(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _lora_stem(value) -> str | None:
    if not isinstance(value, str):
        return None
    stem = PurePosixPath(value.strip().replace("\\", "/")).stem.strip()
    return stem or None


def _unanimous(values: list):
    if not values or any(item is None for item in values):
        return None
    first = values[0]
    if any(item != first for item in values):
        return None
    return first


def workflow_sample_facts(workflow: dict) -> tuple[int | None, str | None, tuple[str, ...]]:
    """Steps, sampler name, and LoRA stems from a workflow graph.

    KSampler and KSamplerAdvanced supply both numbers when their inputs are
    literals. KSamplerSelect plus BasicScheduler are used only when those
    sampler nodes are absent. LoRA names come from LoraLoader and
    LoraLoaderModelOnly. Bypassed nodes are ignored. Linked or conflicting
    values become None rather than a guess. Prompt text is not read.
    """
    if not isinstance(workflow, dict):
        return None, None, ()
    primary_steps: list = []
    primary_samplers: list = []
    extra_steps: list = []
    extra_samplers: list = []
    loras: list[str] = []
    seen: set[str] = set()
    for node in _workflow_nodes(workflow):
        if _node_bypassed(node):
            continue
        kind = _node_class(node)
        inputs = _node_inputs(node)
        if kind in _PRIMARY_SAMPLER_TYPES:
            primary_steps.append(_step_count(inputs.get("steps")))
            primary_samplers.append(_sampler_name(inputs.get("sampler_name")))
        elif kind in _SAMPLER_SELECT_TYPES:
            extra_samplers.append(_sampler_name(inputs.get("sampler_name")))
        elif kind in _STEP_SOURCE_TYPES:
            extra_steps.append(_step_count(inputs.get("steps")))
        elif kind in _LORA_LOADER_TYPES:
            stem = _lora_stem(inputs.get("lora_name"))
            if stem and stem not in seen:
                seen.add(stem)
                loras.append(stem)
    if primary_steps or primary_samplers:
        steps = _unanimous(primary_steps)
        sampler = _unanimous(primary_samplers)
    else:
        steps = _unanimous(extra_steps) if extra_steps else None
        sampler = _unanimous(extra_samplers) if extra_samplers else None
    return steps, sampler, tuple(loras)


def sample_facts_for_image(image) -> tuple[int | None, str | None, tuple[str, ...]]:
    """Read sampler facts from the workflow file this image's model submits."""
    path = workflow_path_for(
        getattr(image, "model", None),
        enhance=bool(getattr(image, "llm_prompt_enhance", False)),
    )
    if not path:
        return None, None, ()
    with open(_resolve_workflow_path(path), "r", encoding="utf-8") as handle:
        workflow = json.load(handle)
    return workflow_sample_facts(workflow)


def _numeric_cfg(value) -> float | None:
    if isinstance(value, bool) or value is None or isinstance(value, list):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _plain_int(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _link_target_id(value) -> str | None:
    if isinstance(value, (list, tuple)) and value:
        target = value[0]
        if isinstance(target, (str, int)) and not isinstance(target, bool):
            return str(target)
    return None


def _latent_size_from_sampler(
    workflow_api: dict,
    sampler_node: dict,
) -> tuple[int, int] | tuple[None, None]:
    nodes_by_id = {
        str(node_id): node
        for node_id, node in workflow_api.items()
        if isinstance(node, dict)
    }
    target_id = _link_target_id(_node_inputs(sampler_node).get("latent_image"))
    visited: set[str] = set()
    for _ in range(3):
        if target_id is None or target_id in visited:
            break
        visited.add(target_id)
        node = nodes_by_id.get(target_id)
        if not isinstance(node, dict):
            break
        inputs = _node_inputs(node)
        width = _plain_int(inputs.get("width"))
        height = _plain_int(inputs.get("height"))
        if width is not None and height is not None:
            return width, height
        next_id = _link_target_id(inputs.get("latent_image"))
        if next_id is None:
            next_id = _link_target_id(inputs.get("samples"))
        target_id = next_id
    return None, None


def extract_generation_settings(workflow_api: dict) -> dict:
    """Extract seed, size, steps, cfg, sampler, and scheduler from a patched workflow."""
    empty = {
        "seed": None,
        "width": None,
        "height": None,
        "steps": None,
        "cfg": None,
        "sampler": None,
        "scheduler": None,
    }
    if not isinstance(workflow_api, dict):
        return empty

    primary_sampler = None
    seeds: list = []
    steps_list: list = []
    cfgs: list = []
    samplers: list = []
    schedulers: list = []
    extra_samplers: list = []
    extra_steps: list = []
    extra_schedulers: list = []
    widths: list = []
    heights: list = []

    for node in _workflow_nodes(workflow_api):
        if _node_bypassed(node):
            continue
        kind = _node_class(node)
        inputs = _node_inputs(node)
        if kind in _PRIMARY_SAMPLER_TYPES:
            if primary_sampler is None:
                primary_sampler = node
            raw_seed = inputs["seed"] if "seed" in inputs else inputs.get("noise_seed")
            seeds.append(_step_count(raw_seed))
            steps_list.append(_step_count(inputs.get("steps")))
            cfgs.append(_numeric_cfg(inputs.get("cfg")))
            samplers.append(_sampler_name(inputs.get("sampler_name")))
            schedulers.append(_sampler_name(inputs.get("scheduler")))
        elif kind in _SAMPLER_SELECT_TYPES:
            extra_samplers.append(_sampler_name(inputs.get("sampler_name")))
        elif kind in _STEP_SOURCE_TYPES:
            extra_steps.append(_step_count(inputs.get("steps")))
            extra_schedulers.append(_sampler_name(inputs.get("scheduler")))
        elif kind in _STANDARD_LATENT_CLASS_TYPES:
            widths.append(_step_count(inputs.get("width")))
            heights.append(_step_count(inputs.get("height")))

    width, height = (
        _latent_size_from_sampler(workflow_api, primary_sampler)
        if primary_sampler is not None
        else (None, None)
    )
    if width is None or height is None:
        width = _unanimous(widths)
        height = _unanimous(heights)

    return {
        "seed": _unanimous(seeds),
        "width": width,
        "height": height,
        "steps": _unanimous(steps_list) if steps_list else (_unanimous(extra_steps) if extra_steps else None),
        "cfg": _unanimous(cfgs),
        "sampler": _unanimous(samplers) if samplers else (_unanimous(extra_samplers) if extra_samplers else None),
        "scheduler": _unanimous(schedulers) if schedulers else (_unanimous(extra_schedulers) if extra_schedulers else None),
    }


def format_generation_log(
    model_key: str,
    positive: str,
    negative: str,
    settings: dict,
) -> str:
    """Format a single-line INFO summary of the ComfyUI generation settings."""
    model_str = getattr(model_key, "value", model_key) or "?"
    settings = settings or {}
    return (
        f"ComfyUI generation settings: model={model_str} "
        f"seed={settings.get('seed')} "
        f"width={settings.get('width')} "
        f"height={settings.get('height')} "
        f"steps={settings.get('steps')} "
        f"cfg={settings.get('cfg')} "
        f"sampler={settings.get('sampler')} "
        f"scheduler={settings.get('scheduler')} "
        f"positive={repr(positive or '')} "
        f"negative={repr(negative or '')}"
    )
