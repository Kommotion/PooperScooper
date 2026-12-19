"""Multi-image /imagegen generate, requested_seed hook, pickers, and partial failures. No network."""

from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord import ui
from PIL import Image as PILImage

from cogs import mts_image_jobs
from cogs.imagediffusion import (
    DefaultChoice,
    ImageDiffusion,
    ImageGenPrefView,
    ModelTipsButton,
    MultiImagePickerView,
    PromptDetailButton,
    _normalize_image_count,
    build_generation_card,
    post_generation_result,
)
from cogs.utils.image_models import (
    ComfyKrea2IdentityEditModel,
    ComfyKrea2TurboModel,
    ComfyOutput,
    ComfyQwenImage21Model,
    ComfyWaiIllustriousModel,
    ImageCreation,
    Models,
    NsfwLevel,
)


def _run(coro):
    return asyncio.run(coro)


def _png_bytes(width: int = 32, height: int = 48) -> bytes:
    buf = BytesIO()
    PILImage.new("RGB", (width, height), (20, 40, 60)).save(buf, format="PNG")
    return buf.getvalue()


def _fake_channel():
    calls: list[dict] = []

    async def send(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id=len(calls), edit=AsyncMock())

    return SimpleNamespace(send=send, guild=SimpleNamespace(id=10), calls=calls)


def _fake_interaction(
    *,
    user_id: int = 42,
    guild_id: int = 10,
    channel_id: int = 100,
    channel=None,
    roles=None,
    cog=None,
    stats_cog=None,
    delete=None,
):
    response = SimpleNamespace(
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        defer=AsyncMock(),
        is_done=lambda: False,
    )

    def get_cog(name: str):
        if name == "ImageDiffusion":
            return cog
        if name == "WeeklyStats":
            return stats_cog
        return None

    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, mention=f"<@{user_id}>", roles=list(roles or [])),
        guild_id=guild_id,
        channel_id=channel_id,
        channel=channel if channel is not None else _fake_channel(),
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
        message=SimpleNamespace(delete=delete if delete is not None else AsyncMock()),
        client=SimpleNamespace(get_cog=get_cog),
    )


_BUTTON_EMOJIS = {
    "Regenerate": "🔁",
    "Edit": "✏️",
    "Settings": "⚙️",
    "Tips": "💡",
    "Delete": "🗑️",
}


def _find_button(view: ui.LayoutView, name: str):
    emoji = _BUTTON_EMOJIS.get(name, name)
    for item in view.walk_children():
        if isinstance(item, ModelTipsButton) and str(item.item.emoji) == emoji:
            return item
        if isinstance(item, ui.Button) and str(getattr(item, "emoji", "")) == emoji:
            return item
        if isinstance(item, ui.Button) and item.label == name:
            return item
    return None


def _galleries(view: ui.LayoutView) -> list[ui.MediaGallery]:
    return [item for item in view.walk_children() if isinstance(item, ui.MediaGallery)]


def _containers(view: ui.LayoutView) -> list[ui.Container]:
    return [item for item in view.walk_children() if isinstance(item, ui.Container)]


def _text_displays(view: ui.LayoutView) -> list[ui.TextDisplay]:
    return [item for item in view.walk_children() if isinstance(item, ui.TextDisplay)]


def _make_cog(models: dict, *, stats_cog=None) -> ImageDiffusion:
    cog = ImageDiffusion.__new__(ImageDiffusion)
    cog.image_queue = asyncio.Queue(maxsize=30)
    cog.models = models
    cog.comfy_ready = asyncio.Event()
    cog.comfy_ready.set()
    cog.comfy_startup_error = None
    cog.bot = SimpleNamespace(
        get_cog=lambda name: stats_cog if name == "WeeklyStats" else None
    )
    return cog


def test_generate_command_exposes_count_range_1_to_4_and_normalizes():
    generate = ImageDiffusion.imagegen_group.get_command("generate")
    param = generate.get_parameter("count")
    assert param is not None
    assert param.type == discord.AppCommandOptionType.integer
    assert param.required is False
    assert param.default == 1
    assert param.min_value == 1
    assert param.max_value == 4
    assert "1-4" in param.description

    assert _normalize_image_count(None) == 1
    assert _normalize_image_count(True) == 1
    assert _normalize_image_count(0) == 1
    assert _normalize_image_count(-3) == 1
    assert _normalize_image_count(1) == 1
    assert _normalize_image_count(2) == 2
    assert _normalize_image_count(3) == 3
    assert _normalize_image_count(4) == 4
    assert _normalize_image_count(99) == 4
    assert _normalize_image_count("bad") == 1


def test_requested_seed_hook_overrides_random_and_none_keeps_random(monkeypatch):
    png = _png_bytes(16, 16)
    submitted_prompts: list[dict] = []

    def fake_post_prompt(*, prompt, host, port):
        submitted_prompts.append(prompt)
        return {"prompt_id": f"pid-{len(submitted_prompts)}"}

    monkeypatch.setattr("cogs.utils.image_models.comfy_client.post_prompt", fake_post_prompt)
    monkeypatch.setattr(
        "cogs.utils.image_models.comfy_client.wait_for_result",
        lambda *args, **kwargs: [{"filename": "out.png", "subfolder": "", "type": "output"}],
    )
    monkeypatch.setattr(
        "cogs.utils.image_models.comfy_client.get_image_bytes",
        lambda *args, **kwargs: png,
    )
    monkeypatch.setattr("cogs.utils.image_models.comfy_client.delete_media_files", lambda infos: None)
    monkeypatch.setattr("cogs.utils.image_models.comfy_client.delete_media_file", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "cogs.utils.image_models.comfy_client.upload_image",
        lambda *args, **kwargs: {"load_name": "tmp.png", "name": "tmp.png", "subfolder": "", "type": "input"},
    )

    random_calls: list[int] = []

    def fake_randbits(bits: int) -> int:
        random_calls.append(bits)
        return 999888777

    monkeypatch.setattr("cogs.utils.image_models.random.getrandbits", fake_randbits)

    # 1. BaseComfyWorkflowModel (WAI Illustrious): explicit requested_seed including 0, plus None
    wai = ComfyWaiIllustriousModel()
    wai._ui_workflow_template = {
        "3": {"class_type": "KSampler", "inputs": {"seed": 1, "steps": 15, "cfg": 5, "sampler_name": "euler", "scheduler": "normal"}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 512, "height": 512}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
    }
    img_explicit = ImageCreation("cat", Models.ANIME_WAI_ILLUSTRIOUS, requested_seed=123456)
    _run(wai.generate(img_explicit))
    assert submitted_prompts[-1]["3"]["inputs"]["seed"] == 123456
    assert img_explicit.generation_settings["seed"] == 123456
    assert random_calls == []

    img_zero = ImageCreation("cat", Models.ANIME_WAI_ILLUSTRIOUS, requested_seed=0)
    _run(wai.generate(img_zero))
    assert submitted_prompts[-1]["3"]["inputs"]["seed"] == 0
    assert img_zero.generation_settings["seed"] == 0
    assert random_calls == []

    img_random = ImageCreation("cat", Models.ANIME_WAI_ILLUSTRIOUS)
    assert img_random.requested_seed is None
    _run(wai.generate(img_random))
    assert submitted_prompts[-1]["3"]["inputs"]["seed"] == 999888777
    assert img_random.generation_settings["seed"] == 999888777
    assert random_calls == [64]

    # 2. ComfyKrea2TurboModel (with llm_prompt_enhance=True)
    krea = ComfyKrea2TurboModel()
    krea._enhance_workflow_template = {
        "3": {"class_type": "KSampler", "inputs": {"seed": 1, "steps": 8, "cfg": 1, "sampler_name": "euler", "scheduler": "simple"}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 1024, "height": 1024}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ["16", 0]}},
        "16": {"class_type": "TextGenerate", "inputs": {"prompt": "", "sampling_mode": {"seed": 1}}},
    }
    krea_img = ImageCreation("lighthouse", Models.KREA2_TURBO, llm_prompt_enhance=True, requested_seed=555111)
    _run(krea.generate(krea_img))
    assert submitted_prompts[-1]["3"]["inputs"]["seed"] == 555111
    assert submitted_prompts[-1]["16"]["inputs"]["sampling_mode"]["seed"] == 555111
    assert krea_img.generation_settings["seed"] == 555111

    # 3. ComfyQwenImage21Model
    qwen = ComfyQwenImage21Model()
    qwen._ui_workflow_template = {
        "20": {"class_type": "TextEncodeQwenImage21", "inputs": {"prompt": "", "negative_prompt": ""}},
        "3": {"class_type": "KSampler", "inputs": {"seed": 1, "steps": 8, "cfg": 1, "sampler_name": "euler", "scheduler": "simple"}},
    }
    qwen_img = ImageCreation("fox", Models.QWEN_IMAGE_21, requested_seed=777222)
    _run(qwen.generate(qwen_img))
    assert submitted_prompts[-1]["3"]["inputs"]["seed"] == 777222
    assert qwen_img.generation_settings["seed"] == 777222

    # 4. ComfyKrea2IdentityEditModel
    edit = ComfyKrea2IdentityEditModel()
    edit._ui_workflow_template = {
        "53": {"class_type": "KSampler", "inputs": {"seed": 1, "steps": 8, "cfg": 1, "sampler_name": "euler", "scheduler": "simple"}},
        "72": {"class_type": "LoadImage", "inputs": {"image": "in.png"}},
        "79": {"class_type": "Krea2EditModelPatch", "inputs": {"ref_boost": 2.0}},
        "82": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1024, "height": 1024}},
        "84": {"class_type": "Krea2EditGroundedEncode", "inputs": {"prompt": ""}},
        "85": {"class_type": "Krea2EditGroundedEncode", "inputs": {"prompt": ""}},
    }
    edit_img = ImageCreation("red hat", Models.KREA2_IDENTITY_EDIT, source_image_bytes=png, requested_seed=888333)
    _run(edit.generate(edit_img))
    assert submitted_prompts[-1]["53"]["inputs"]["seed"] == 888333
    assert edit_img.generation_settings["seed"] == 888333


def test_count_one_behavior_is_unchanged(monkeypatch):
    monkeypatch.setattr("cogs.imagediffusion.comfy_client.is_comfy_running", lambda: True)
    seen_requested_seeds: list[int | None] = []

    class FakeModel:
        async def generate(self, image):
            seen_requested_seeds.append(image.requested_seed)
            image.generation_settings = {"seed": 424242, "width": 64, "height": 64}
            return ComfyOutput([PILImage.new("RGB", (64, 64), (10, 20, 30))]), "pos", "neg", 2.5

    channel = _fake_channel()
    cog = _make_cog({Models.KREA2_TURBO: FakeModel()})
    cog._is_allowed_channel = lambda gid, cid: True
    interaction = _fake_interaction(channel=channel, cog=cog)

    async def scenario():
        await ImageDiffusion.generate.callback(
            cog,
            interaction,
            model=Models.KREA2_TURBO.value,
            prompt="a sunset over hills",
            count=1,
        )
        # Exact same default queued message
        sent_q = interaction.response.send_message.await_args
        assert sent_q.args[0] == "Added your prompt to the generation queue"
        assert cog.image_queue.qsize() == 1
        entry = await cog.image_queue.get()
        await cog._image_generation_interaction(entry)

    _run(scenario())

    assert seen_requested_seeds == [None]
    assert len(channel.calls) == 1
    call = channel.calls[0]
    assert "file" in call and "files" not in call
    assert call["file"].filename == "generated.png"
    card = call["view"]
    assert isinstance(card, PromptDetailButton)
    assert card.is_multi_image is False

    # Settings embed unchanged
    async def check_buttons():
        settings_click = _fake_interaction(user_id=9, cog=cog)
        await _find_button(card, "Settings").callback(settings_click)
        embed = settings_click.response.send_message.await_args.kwargs["embed"]
        fields = {f.name: f.value for f in embed.fields}
        assert fields["Seed"] == "424242"
        assert "Seeds" not in fields
        assert fields["Generation time"] == "2.50 seconds"
        assert "Total generation time" not in fields

        # Repeat queues directly (no picker)
        regen_click = _fake_interaction(user_id=11, cog=cog)
        await _find_button(card, "Regenerate").callback(regen_click)
        regen_sent = regen_click.response.send_message.await_args
        assert regen_sent.args[0] == "Queued a new generation with the same settings!"
        assert "view" not in regen_sent.kwargs
        assert cog.image_queue.qsize() == 1

        # Pencil opens ImageGenPrefView directly (no picker)
        edit_click = _fake_interaction(user_id=12, cog=cog)
        await _find_button(card, "Edit").callback(edit_click)
        edit_sent = edit_click.response.send_message.await_args
        assert edit_sent.args[0] == "Edit your options before regenerating:"
        assert isinstance(edit_sent.kwargs["view"], ImageGenPrefView)

    _run(check_buttons())


@pytest.mark.parametrize("count", [2, 3, 4])
def test_multi_image_generation_counts_2_3_4_and_card_layout(monkeypatch, count):
    monkeypatch.setattr("cogs.imagediffusion.comfy_client.is_comfy_running", lambda: True)
    base_seed = 100000
    monkeypatch.setattr("cogs.imagediffusion.random.getrandbits", lambda bits: base_seed)

    received_seeds: list[int | None] = []
    recorded_stats: list[dict] = []

    class FakeModel:
        async def generate(self, image):
            received_seeds.append(image.requested_seed)
            image.generation_settings = {
                "seed": image.requested_seed,
                "width": 832,
                "height": 1216,
            }
            img = PILImage.new("RGB", (832, 1216), (len(received_seeds) * 40, 20, 30))
            return ComfyOutput([img]), "full pos", "full neg", 1.5

    stats_cog = SimpleNamespace(
        record_imagegen=lambda guild_id, **kw: recorded_stats.append({"guild_id": guild_id, **kw})
    )
    channel = _fake_channel()
    cog = _make_cog({Models.ANIME_WAI_ILLUSTRIOUS: FakeModel()}, stats_cog=stats_cog)
    cog._is_allowed_channel = lambda gid, cid: True
    interaction = _fake_interaction(user_id=55, guild_id=10, channel=channel, cog=cog, stats_cog=stats_cog)

    async def scenario():
        await ImageDiffusion.generate.callback(
            cog,
            interaction,
            model=Models.ANIME_WAI_ILLUSTRIOUS.value,
            prompt="moonlit lantern festival",
            negative_prompt="blurry",
            count=count,
        )
        # Single queue entry for the whole multi-image job
        assert cog.image_queue.qsize() == 1
        entry = await cog.image_queue.get()
        await cog._image_generation_interaction(entry)

    _run(scenario())

    expected_seeds = [base_seed + i for i in range(count)]
    assert received_seeds == expected_seeds
    assert len(recorded_stats) == count
    assert all(item["success"] is True for item in recorded_stats)

    assert len(channel.calls) == 1
    call = channel.calls[0]
    assert "content" not in call
    assert "file" not in call
    assert [f.filename for f in call["files"]] == [f"generated_{i}.png" for i in range(1, count + 1)]

    # AllowedMentions safety
    mentions = call["allowed_mentions"]
    assert mentions.everyone is False
    assert mentions.roles is False
    assert mentions.users is True
    assert mentions.replied_user is True

    # Card layout: one MediaGallery with N items, no container, 5 icon buttons in order
    card = call["view"]
    assert isinstance(card, PromptDetailButton)
    assert card.is_multi_image is True
    assert card.image_count == count
    assert _containers(card) == []
    galleries = _galleries(card)
    assert len(galleries) == 1
    assert [item.media.url for item in galleries[0].items] == [
        f"attachment://generated_{i}.png" for i in range(1, count + 1)
    ]
    assert isinstance(card.children[0], ui.MediaGallery)

    texts = [td.content for td in _text_displays(card)]
    assert texts[0] == "-# Requested by <@55> · 🟠 WAI Illustrious"
    assert texts[1] == "> -# moonlit lantern festival"

    action_rows = [item for item in card.walk_children() if isinstance(item, ui.ActionRow)]
    assert len(action_rows) == 1
    buttons = [
        (
            (item.item.label, str(item.item.emoji), item.item.style)
            if isinstance(item, ModelTipsButton)
            else (item.label, str(item.emoji), item.style)
        )
        for item in action_rows[0].children
    ]
    assert buttons == [
        (None, "🔁", discord.ButtonStyle.green),
        (None, "✏️", discord.ButtonStyle.blurple),
        (None, "⚙️", discord.ButtonStyle.secondary),
        (None, "💡", discord.ButtonStyle.secondary),
        (None, "🗑️", discord.ButtonStyle.red),
    ]

    # Settings embed lists per-image seeds and Total generation time
    async def check_settings():
        click = _fake_interaction(user_id=77, cog=cog)
        await _find_button(card, "Settings").callback(click)
        kwargs = click.response.send_message.await_args.kwargs
        assert kwargs["ephemeral"] is True
        embed = kwargs["embed"]
        fields = {f.name: f.value for f in embed.fields}
        assert "Seed" not in fields
        expected_seed_lines = "\n".join(
            f"#{idx + 1}: {seed}" for idx, seed in enumerate(expected_seeds)
        )
        assert fields["Seeds"] == expected_seed_lines
        assert fields["Total generation time"] == f"{1.5 * count:.2f} seconds"
        assert "Generation time" not in fields
        assert fields["Size"] == "832×1216"
        assert fields["User Prompt"] == "moonlit lantern festival"

    _run(check_settings())


def test_multi_image_seed_wraps_at_64_bit_boundary(monkeypatch):
    monkeypatch.setattr("cogs.imagediffusion.comfy_client.is_comfy_running", lambda: True)
    max_seed = (1 << 64) - 1
    monkeypatch.setattr("cogs.imagediffusion.random.getrandbits", lambda bits: max_seed)

    received_seeds: list[int | None] = []

    class FakeModel:
        async def generate(self, image):
            received_seeds.append(image.requested_seed)
            image.generation_settings = {"seed": image.requested_seed, "width": 64, "height": 64}
            return ComfyOutput([PILImage.new("RGB", (64, 64))]), "pos", "neg", 1.0

    channel = _fake_channel()
    cog = _make_cog({Models.KREA2_TURBO: FakeModel()})
    image = ImageCreation("wrap test", Models.KREA2_TURBO, interaction=_fake_interaction(channel=channel))
    image.count = 3

    _run(cog._image_generation_interaction(image))

    assert received_seeds == [max_seed, 0, 1]
    assert card_seeds_from(channel.calls[0]["view"]) == (max_seed, 0, 1)


def card_seeds_from(card: PromptDetailButton):
    return card.seeds


def test_repeat_and_edit_pickers_on_multi_card_and_cooldown(monkeypatch):
    cog = _make_cog({})
    queued: list[tuple[ImageCreation, dict]] = []

    async def fake_enqueue(entry, interaction, **kwargs):
        queued.append((entry, kwargs))
        await interaction.response.send_message(
            kwargs["queued_message"], ephemeral=kwargs["ephemeral"]
        )
        return True

    cog.enqueue_image = fake_enqueue

    image = ImageCreation(
        "cyberpunk alley",
        Models.KREA2_TURBO,
        negative_prompt="blurry",
        use_default_positive=False,
        use_default_negative=True,
        nsfw=NsfwLevel.SENSITIVE,
        llm_prompt_enhance=True,
        interaction=SimpleNamespace(user=SimpleNamespace(id=10, mention="<@10>"), guild_id=10),
    )
    card = build_generation_card(
        image,
        positive="cyberpunk alley",
        negative="blurry",
        gen_time=6.0,
        author_id=10,
        guild_id=10,
        media_filenames=("generated_1.png", "generated_2.png", "generated_3.png"),
        seeds=(11, 12, 13),
        image_count=3,
    )

    async def scenario():
        # Non-author user (id=88) taps Repeat -> gets ephemeral #1..#3 picker
        click_repeat = _fake_interaction(user_id=88, cog=cog)
        await _find_button(card, "Regenerate").callback(click_repeat)
        sent_picker = click_repeat.response.send_message.await_args
        assert sent_picker.args[0] == "Which image do you want to regenerate?"
        assert sent_picker.kwargs["ephemeral"] is True
        picker = sent_picker.kwargs["view"]
        assert isinstance(picker, MultiImagePickerView)
        assert picker.timeout is not None and 0 < picker.timeout <= 300
        assert [child.label for child in picker.children] == ["#1", "#2", "#3"]
        assert len(queued) == 0

        # Tap #2 on the repeat picker -> queues ONE normal single-image regeneration
        pick_2_click = _fake_interaction(user_id=88, cog=cog)
        await picker.children[1].callback(pick_2_click)
        assert len(queued) == 1
        entry, kwargs = queued[0]
        assert entry.prompt == "cyberpunk alley"
        assert entry.negative_prompt == "blurry"
        assert entry.model is Models.KREA2_TURBO
        assert entry.use_default_positive is False
        assert entry.use_default_negative is True
        assert entry.nsfw is NsfwLevel.SENSITIVE
        assert entry.llm_prompt_enhance is True
        assert entry.requested_seed is None
        assert getattr(entry, "count", 1) == 1
        assert kwargs["ephemeral"] is True
        assert "#2" in kwargs["queued_message"]

        # Same user immediately clicking Repeat again hits the 30s cooldown
        cooldown_click = _fake_interaction(user_id=88, cog=cog)
        await _find_button(card, "Regenerate").callback(cooldown_click)
        cd_msg = cooldown_click.response.send_message.await_args
        assert "too quickly" in cd_msg.args[0]
        assert cd_msg.kwargs["ephemeral"] is True

        # Another user (id=99) taps Pencil -> gets ephemeral #1..#3 edit picker
        click_edit = _fake_interaction(user_id=99, cog=cog)
        await _find_button(card, "Edit").callback(click_edit)
        sent_edit_picker = click_edit.response.send_message.await_args
        assert sent_edit_picker.args[0] == "Which image do you want to edit?"
        assert sent_edit_picker.kwargs["ephemeral"] is True
        edit_picker = sent_edit_picker.kwargs["view"]
        assert isinstance(edit_picker, MultiImagePickerView)
        assert [child.label for child in edit_picker.children] == ["#1", "#2", "#3"]

        # Tap #3 on the edit picker -> opens ImageGenPrefView with same defaults
        pick_3_click = _fake_interaction(user_id=99, cog=cog)
        await edit_picker.children[2].callback(pick_3_click)
        sent_pref = pick_3_click.response.send_message.await_args
        assert sent_pref.args[0] == "Edit your options before regenerating:"
        assert sent_pref.kwargs["ephemeral"] is True
        pref_view = sent_pref.kwargs["view"]
        assert isinstance(pref_view, ImageGenPrefView)
        assert pref_view.cog is cog
        assert pref_view.model is Models.KREA2_TURBO
        assert pref_view.default_pos == DefaultChoice.NO
        assert pref_view.default_neg == DefaultChoice.YES
        assert pref_view.nsfw is NsfwLevel.SENSITIVE
        assert pref_view.llm_prompt_enhance == DefaultChoice.YES
        assert pref_view.initial_prompt == "cyberpunk alley"
        assert pref_view.initial_negative_prompt == "blurry"

        # ImageGenPrefView.model_callback still coerces string value to Models enum
        pref_view.model_select = SimpleNamespace(values=["anime_wai_illustrious"])
        select_click = _fake_interaction(user_id=99, cog=cog)
        await pref_view.model_callback(select_click)
        assert pref_view.model is Models.ANIME_WAI_ILLUSTRIOUS
        assert isinstance(pref_view.model, Models)

        # User 99 immediately clicking Edit again hits 30s cooldown
        edit_cd_click = _fake_interaction(user_id=99, cog=cog)
        await _find_button(card, "Edit").callback(edit_cd_click)
        assert "too quickly" in edit_cd_click.response.send_message.await_args.args[0]

    _run(scenario())


def test_identity_edit_guard_and_halloweenify_not_multi_image():
    cog = _make_cog({})
    # Identity Edit card: edit button still rejects with the Identity Edit guard
    id_image = ImageCreation("add hat", Models.KREA2_IDENTITY_EDIT, source_image_bytes=b"abc")
    id_card = build_generation_card(
        id_image,
        positive="add hat",
        negative="",
        gen_time=2.0,
        author_id=5,
        guild_id=10,
        media_filenames=("generated_1.png", "generated_2.png"),
        image_count=2,
    )

    # Halloweenify card has 2 attachments (original + halloweenified) but is NOT a multi-image card
    h_image = ImageCreation(
        "spooky",
        Models.KREA2_IDENTITY_EDIT,
        source_image_bytes=_png_bytes(16, 16),
        retain_source=True,
    )
    h_card = build_generation_card(
        h_image,
        positive="spooky",
        negative="",
        gen_time=3.0,
        author_id=5,
        guild_id=10,
        media_filenames=("original.png", "halloweenified.png"),
    )
    assert h_card.is_multi_image is False

    async def scenario():
        click = _fake_interaction(user_id=5, cog=cog)
        await _find_button(id_card, "Edit").callback(click)
        sent = click.response.send_message.await_args
        assert "Identity Edit" in sent.args[0]
        assert "view" not in sent.kwargs

    _run(scenario())


def test_timeout_disables_all_buttons_on_multi_card_and_picker():
    image = ImageCreation("forest cabin", Models.ANIME_WAI_ILLUSTRIOUS)
    card = build_generation_card(
        image,
        positive="forest cabin",
        negative="",
        gen_time=4.0,
        author_id=7,
        guild_id=10,
        media_filenames=("generated_1.png", "generated_2.png"),
        seeds=(10, 11),
        image_count=2,
    )
    card.message = SimpleNamespace(edit=AsyncMock())

    picker = MultiImagePickerView(card, action="regenerate", image_count=2)
    picker.message = SimpleNamespace(edit=AsyncMock())

    async def scenario():
        await card.on_timeout()
        await picker.on_timeout()

    _run(scenario())

    card.message.edit.assert_awaited_once_with(view=card)
    regular_buttons = [item for item in card.walk_children() if isinstance(item, ui.Button)]
    tips_items = [item for item in card.walk_children() if isinstance(item, ModelTipsButton)]
    assert len(regular_buttons) == 4
    assert len(tips_items) == 1
    assert all(btn.disabled is True for btn in regular_buttons)
    assert tips_items[0].item.disabled is True

    picker.message.edit.assert_awaited_once_with(view=picker)
    assert all(btn.disabled is True for btn in picker.children)


def test_tips_and_delete_work_on_multi_card(monkeypatch):
    monkeypatch.setattr(
        "cogs.imagediffusion.get_guild_config",
        lambda gid: SimpleNamespace(image_diffusion_moderator_role_id=999),
    )
    image = ImageCreation("starry lake", Models.ANIME_WAI_ILLUSTRIOUS)
    card = build_generation_card(
        image,
        positive="starry lake",
        negative="",
        gen_time=5.0,
        author_id=7,
        guild_id=10,
        media_filenames=("generated_1.png", "generated_2.png"),
        seeds=(1, 2),
        image_count=2,
    )

    async def scenario():
        tips_click = _fake_interaction(user_id=22)
        await _find_button(card, "Tips").callback(tips_click)
        assert tips_click.response.send_message.await_args.kwargs["ephemeral"] is True

        delete_click = _fake_interaction(user_id=7)
        await _find_button(card, "Delete").callback(delete_click)
        delete_click.response.defer.assert_awaited_once()
        delete_click.message.delete.assert_awaited_once()

    _run(scenario())


def test_partial_failure_posts_successes_and_channel_note(monkeypatch):
    monkeypatch.setattr("cogs.imagediffusion.comfy_client.is_comfy_running", lambda: True)
    monkeypatch.setattr("cogs.imagediffusion.random.getrandbits", lambda bits: 5000)

    attempts = 0
    stats_calls: list[dict] = []

    class FlakyModel:
        async def generate(self, image):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise RuntimeError("comfy hiccup")
            image.generation_settings = {"seed": image.requested_seed, "width": 64, "height": 64}
            return ComfyOutput([PILImage.new("RGB", (64, 64), (attempts * 30, 10, 10))]), "pos", "neg", 2.0

    stats_cog = SimpleNamespace(
        record_imagegen=lambda guild_id, **kw: stats_calls.append({"guild_id": guild_id, **kw})
    )
    channel = _fake_channel()
    cog = _make_cog({Models.KREA2_TURBO: FlakyModel()}, stats_cog=stats_cog)
    image = ImageCreation(
        "stormy ocean",
        Models.KREA2_TURBO,
        interaction=_fake_interaction(user_id=15, guild_id=10, channel=channel, cog=cog),
    )
    image.count = 3

    _run(cog._image_generation_interaction(image))

    # 3 weekly stats recorded: success, failure, success
    assert [c["success"] for c in stats_calls] == [True, False, True]

    # Message 1: 2-image card; Message 2: short channel note about the 1 failure
    assert len(channel.calls) == 2
    card_call = channel.calls[0]
    note_call = channel.calls[1]

    assert [f.filename for f in card_call["files"]] == ["generated_1.png", "generated_2.png"]
    card = card_call["view"]
    assert card.image_count == 2
    assert card.seeds == (5000, 5002)
    assert card_call["allowed_mentions"].everyone is False
    assert card_call["allowed_mentions"].roles is False

    assert "1 of 3" in note_call["content"]
    assert note_call["allowed_mentions"].everyone is False
    assert note_call["allowed_mentions"].roles is False

    # Picker only offers #1 and #2 (the posted images)
    async def check_picker():
        click = _fake_interaction(user_id=15, cog=cog)
        await _find_button(card, "Regenerate").callback(click)
        picker = click.response.send_message.await_args.kwargs["view"]
        assert [btn.label for btn in picker.children] == ["#1", "#2"]

    _run(check_picker())


def test_all_fail_uses_existing_error_path_and_posts_no_card(monkeypatch):
    monkeypatch.setattr("cogs.imagediffusion.comfy_client.is_comfy_running", lambda: True)
    monkeypatch.setattr("cogs.imagediffusion.random.getrandbits", lambda bits: 7000)

    stats_calls: list[dict] = []

    class BrokenModel:
        async def generate(self, image):
            raise RuntimeError("GPU OOM")

    stats_cog = SimpleNamespace(
        record_imagegen=lambda guild_id, **kw: stats_calls.append({"guild_id": guild_id, **kw})
    )
    channel = _fake_channel()
    cog = _make_cog({Models.KREA2_TURBO: BrokenModel()}, stats_cog=stats_cog)
    image = ImageCreation(
        "impossible scene",
        Models.KREA2_TURBO,
        interaction=_fake_interaction(user_id=15, guild_id=10, channel=channel, cog=cog),
    )
    image.count = 3

    _run(cog._image_generation_interaction(image))

    assert [c["success"] for c in stats_calls] == [False, False, False]
    assert len(channel.calls) == 1
    err_call = channel.calls[0]
    assert "view" not in err_call
    assert "GPU OOM" in err_call["content"]
    assert err_call["allowed_mentions"].everyone is False
    assert err_call["allowed_mentions"].roles is False


def test_mts_batch_job_still_posts_one_single_image_card_per_prompt():
    channel = _fake_channel()
    job = mts_image_jobs.GenerateJob(
        kind="generate",
        prompts=("first lantern", "second lantern"),
        model=Models.ONE_OBSESSION_ANIMA,
        width=None,
        height=None,
        title="Batch",
        caption="Test",
        channel_id=1,
    )
    generated = [
        mts_image_jobs.GeneratedImage(
            name="job-1.png",
            png_bytes=_png_bytes(64, 64),
            creation=ImageCreation("first lantern", Models.ONE_OBSESSION_ANIMA, guild_id=10, generation_settings={"seed": 111}),
            positive="first lantern",
            negative="",
            gen_time=1.2,
        ),
        mts_image_jobs.GeneratedImage(
            name="job-2.png",
            png_bytes=_png_bytes(64, 64),
            creation=ImageCreation("second lantern", Models.ONE_OBSESSION_ANIMA, guild_id=10, generation_settings={"seed": 222}),
            positive="second lantern",
            negative="",
            gen_time=1.4,
        ),
    ]

    _run(mts_image_jobs.post_generated_images(channel, job, generated))

    assert len(channel.calls) == 2
    for call in channel.calls:
        assert "file" in call and "files" not in call
        assert call["file"].filename == "generated.png"
        card = call["view"]
        assert isinstance(card, PromptDetailButton)
        assert card.is_multi_image is False
        assert len(_galleries(card)[0].items) == 1
