"""Components V2 image result card, real seed capture, and post paths. No network."""

from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord import ui
from PIL import Image as PILImage

from cogs import mts_image_jobs
from cogs.imagediffusion import (
    ImageDiffusion,
    ModelTipsButton,
    PromptDetailButton,
    build_generation_card,
    post_generation_result,
)
from cogs.utils.image_model_tips import get_model_card_style
from cogs.utils.image_models import (
    ComfyKrea2IdentityEditModel,
    ComfyKrea2TurboModel,
    ComfyOutput,
    ComfyWaiIllustriousModel,
    ImageCreation,
    Models,
    is_edit_model,
)
from cogs.utils.image_result_card import (
    DISCORD_V2_MAX_COMPONENTS,
    DISCORD_V2_MAX_TEXT_CHARS,
    PROMPT_CARD_PREVIEW_CHARS,
    count_layout_components,
    format_card_header,
    strip_prompt_boilerplate,
    total_text_display_chars,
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


def _fake_interaction(user_id: int = 999):
    response = SimpleNamespace(
        edit_message=AsyncMock(),
        send_message=AsyncMock(),
        defer=AsyncMock(),
        is_done=lambda: False,
    )
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, mention=f"<@{user_id}>", roles=[]),
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _text_displays(view: ui.LayoutView) -> list[ui.TextDisplay]:
    return [item for item in view.walk_children() if isinstance(item, ui.TextDisplay)]


def _galleries(view: ui.LayoutView) -> list[ui.MediaGallery]:
    return [item for item in view.walk_children() if isinstance(item, ui.MediaGallery)]


def _sections(view: ui.LayoutView) -> list[ui.Section]:
    return [item for item in view.walk_children() if isinstance(item, ui.Section)]


def _containers(view: ui.LayoutView) -> list[ui.Container]:
    return [item for item in view.walk_children() if isinstance(item, ui.Container)]


def _separators(view: ui.LayoutView) -> list[ui.Separator]:
    return [item for item in view.walk_children() if isinstance(item, ui.Separator)]


_BUTTON_EMOJIS = {
    "Regenerate": "🔁",
    "Edit and Regenerate": "✏️",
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


def test_short_prompt_layout_order_no_container_and_icon_only_buttons():
    user = SimpleNamespace(id=123, mention="<@123>")
    image = ImageCreation(
        "line one\nline two",
        Models.ANIME_WAI_ILLUSTRIOUS,
        interaction=SimpleNamespace(user=user, guild_id=10),
        generation_settings={"seed": 777, "width": 1024, "height": 1024},
    )
    card = build_generation_card(
        image,
        positive="pos",
        negative="neg",
        gen_time=3.2,
        author_id=123,
        guild_id=10,
        result_image=PILImage.new("RGB", (832, 1216)),
    )

    assert isinstance(card, ui.LayoutView)
    assert isinstance(card, PromptDetailButton)
    assert card.has_components_v2() is True
    assert _containers(card) == []
    assert _separators(card) == []
    assert _sections(card) == []
    assert not hasattr(card, "container")
    assert _find_button(card, "Show full prompt") is None

    # Exact top-level component order: gallery, requester line, prompt line, tag tip, action row.
    assert [type(item) for item in card.children] == [
        ui.MediaGallery,
        ui.TextDisplay,
        ui.TextDisplay,
        ui.TextDisplay,
        ui.ActionRow,
    ]

    texts = [td.content for td in _text_displays(card)]
    assert texts[0] == "-# Requested by <@123> · 🟠 WAI Illustrious"
    assert texts[1] == "> -# line one line two"
    assert texts[2] == "-# 💡 WAI follows tags better than sentences. Tap the 💡 button for examples."
    assert not any(t.startswith("-# seed ") for t in texts)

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
    tips_btn = action_rows[0].children[3]
    assert isinstance(tips_btn, ModelTipsButton)
    assert tips_btn.custom_id == f"imgtips:{Models.ANIME_WAI_ILLUSTRIOUS.value}"


def test_long_prompt_truncates_on_word_boundary_without_toggle():
    words = [f"word{i}" for i in range(80)]
    long_prompt = " ".join(words)
    assert len(long_prompt) > PROMPT_CARD_PREVIEW_CHARS

    image = ImageCreation(
        long_prompt,
        Models.KREA2_TURBO,
        interaction=SimpleNamespace(user=SimpleNamespace(id=5, mention="<@5>"), guild_id=10),
    )
    card = build_generation_card(
        image,
        positive=long_prompt,
        negative="",
        gen_time=2.0,
        author_id=5,
        guild_id=10,
    )

    assert _containers(card) == []
    assert _sections(card) == []
    assert _find_button(card, "Show full prompt") is None
    # Plain-English model: gallery, requester line, prompt line, action row (no tip line).
    assert [type(item) for item in card.children] == [
        ui.MediaGallery,
        ui.TextDisplay,
        ui.TextDisplay,
        ui.ActionRow,
    ]

    prompt_display = card.children[2]
    assert isinstance(prompt_display, ui.TextDisplay)
    assert prompt_display.content.startswith("> -# ")
    assert not prompt_display.content.startswith(">>> ")
    assert prompt_display.content.endswith("…")
    body = prompt_display.content[5:]
    assert len(body) <= PROMPT_CARD_PREVIEW_CHARS
    # Truncated cleanly at a word boundary, not mid-token.
    last_token = body[:-1].split()[-1]
    assert last_token in words


def test_tag_model_shows_hint_with_short_name_and_plain_model_does_not():
    wai = ImageCreation("1girl, solo", Models.ANIME_WAI_ILLUSTRIOUS)
    wai_card = build_generation_card(
        wai, positive="1girl, solo", negative="", gen_time=1.0, author_id=1, guild_id=1
    )
    wai_texts = [td.content for td in _text_displays(wai_card)]
    assert "-# 💡 WAI follows tags better than sentences. Tap the 💡 button for examples." in wai_texts

    oo_ill = ImageCreation("1girl, solo", Models.ONE_OBSESSION_ILLUSTRIOUS)
    oo_card = build_generation_card(
        oo_ill, positive="1girl, solo", negative="", gen_time=1.0, author_id=1, guild_id=1
    )
    oo_texts = [td.content for td in _text_displays(oo_card)]
    assert "-# 💡 OneObsession follows tags better than sentences. Tap the 💡 button for examples." in oo_texts

    for plain_model in (
        Models.ONE_OBSESSION_ANIMA,
        Models.ANIMA_AESTHETIC,
        Models.KREA2_TURBO,
        Models.FLUX3_KLEIN_INT8,
        Models.REDCRAFT,
        Models.QWEN_IMAGE_21,
        Models.LUSTIFY,
        Models.KREA2_IDENTITY_EDIT,
    ):
        plain = ImageCreation("a cabin in the woods", plain_model)
        card = build_generation_card(
            plain, positive="a cabin in the woods", negative="", gen_time=1.0, author_id=1, guild_id=1
        )
        all_text = "\n".join(td.content for td in _text_displays(card))
        assert "follows tags better than sentences" not in all_text


def test_two_image_result_files_gallery_and_halloweenify_hides_prompt():
    source_png = _png_bytes(64, 64)
    result_img = PILImage.new("RGB", (512, 512), (100, 50, 25))
    image = ImageCreation(
        "secret internal halloween prompt " * 20,
        Models.KREA2_IDENTITY_EDIT,
        interaction=SimpleNamespace(user=SimpleNamespace(id=7, mention="<@7>"), guild_id=10),
        source_image_bytes=source_png,
        retain_source=True,
        caption_label="**Halloweenify** (Vampire)",
        generation_settings={"seed": 9001},
    )
    channel = _fake_channel()

    async def scenario():
        await post_generation_result(
            channel,
            image,
            result_image=result_img,
            positive=image.prompt,
            negative="",
            gen_time=5.4,
            author_id=7,
            guild_id=10,
            allowed_mentions=discord.AllowedMentions(users=True),
        )

    _run(scenario())
    assert len(channel.calls) == 1
    call = channel.calls[0]
    assert "content" not in call
    assert "file" not in call
    assert [f.filename for f in call["files"]] == ["original.png", "halloweenified.png"]

    card = call["view"]
    galleries = _galleries(card)
    assert len(galleries) == 1
    assert [item.media.url for item in galleries[0].items] == [
        "attachment://original.png",
        "attachment://halloweenified.png",
    ]

    all_text = "\n".join(td.content for td in _text_displays(card))
    assert "-# **Halloweenify** (Vampire) — Requested by <@7> · ⚪ Identity Edit" in all_text
    assert "secret internal halloween prompt" not in all_text
    assert _containers(card) == []
    assert _sections(card) == []
    assert isinstance(card.children[0], ui.MediaGallery)
    assert "seed 9001" not in all_text


def test_no_visible_footer_and_settings_embed_shows_seed_size_and_gen_time():
    # Real seed + PIL result dimensions take precedence over settings dimensions.
    with_seed = ImageCreation(
        "a sunset",
        Models.KREA2_TURBO,
        generation_settings={"seed": 987654321, "width": 512, "height": 512},
    )
    card = build_generation_card(
        with_seed,
        positive="a sunset",
        negative="",
        gen_time=4.3,
        author_id=1,
        guild_id=1,
        result_image=PILImage.new("RGB", (1024, 768)),
    )
    card_text = "\n".join(td.content for td in _text_displays(card))
    assert "seed " not in card_text
    assert "×" not in card_text

    # PNG bytes header provides dimensions when no PIL image is passed.
    from_png = ImageCreation("a sunset", Models.KREA2_TURBO, generation_settings={"seed": 42})
    png_card = build_generation_card(
        from_png,
        positive="a sunset",
        negative="",
        gen_time=2.0,
        author_id=1,
        guild_id=1,
        png_bytes=_png_bytes(640, 480),
    )
    png_text = "\n".join(td.content for td in _text_displays(png_card))
    assert "seed " not in png_text
    assert "×" not in png_text

    # Settings width/height fallback when neither PIL image nor valid PNG bytes are present.
    from_settings = ImageCreation(
        "a sunset",
        Models.KREA2_TURBO,
        generation_settings={"seed": None, "width": 768, "height": 1280},
    )
    settings_card = build_generation_card(
        from_settings,
        positive="a sunset",
        negative="",
        gen_time=1.5,
        author_id=1,
        guild_id=1,
    )
    settings_text = "\n".join(td.content for td in _text_displays(settings_card))
    assert "seed " not in settings_text
    assert "×" not in settings_text

    # Both seed and size unknown -> Settings embed shows Unknown.
    bare = ImageCreation("a sunset", Models.KREA2_TURBO, generation_settings=None)
    bare_card = build_generation_card(
        bare,
        positive="a sunset",
        negative="",
        gen_time=0.8,
        author_id=1,
        guild_id=1,
    )

    async def check_settings():
        for c, exp_seed, exp_size, exp_time in (
            (card, "987654321", "1024×768", "4.30 seconds"),
            (png_card, "42", "640×480", "2.00 seconds"),
            (settings_card, "Unknown", "768×1280", "1.50 seconds"),
            (bare_card, "Unknown", "Unknown", "0.80 seconds"),
        ):
            click = _fake_interaction(user_id=101)
            await _find_button(c, "Settings").callback(click)
            embed = click.response.send_message.await_args.kwargs["embed"]
            fields = {f.name: f.value for f in embed.fields}
            assert fields["Seed"] == exp_seed
            assert fields["Size"] == exp_size
            assert fields["Generation time"] == exp_time

    _run(check_settings())


def test_limits_hold_for_6000_char_prompt_and_long_content_prefix():
    huge_prompt = " ".join(f"promptword{i}" for i in range(600))
    assert len(huge_prompt) > 6000
    huge_prefix = "Prefix heading " * 250
    assert len(huge_prefix) > 3000

    image = ImageCreation(
        huge_prompt,
        Models.ANIME_WAI_ILLUSTRIOUS,
        interaction=SimpleNamespace(user=SimpleNamespace(id=55, mention="<@55>"), guild_id=10),
        generation_settings={"seed": 123456789012345, "width": 1024, "height": 1024},
    )
    card = build_generation_card(
        image,
        positive=huge_prompt,
        negative="",
        gen_time=12.3,
        author_id=55,
        guild_id=10,
        content_prefix=huge_prefix,
    )

    assert _containers(card) == []
    assert _find_button(card, "Show full prompt") is None
    assert count_layout_components(card) <= DISCORD_V2_MAX_COMPONENTS
    assert total_text_display_chars(card) <= DISCORD_V2_MAX_TEXT_CHARS
    texts = [td.content for td in _text_displays(card)]
    assert texts[0] == "-# Requested by <@55> · 🟠 WAI Illustrious"
    assert texts[1].startswith("-# Prefix heading")


def test_on_timeout_disables_all_five_icon_buttons_including_tips():
    long_prompt = "word " * 100
    image = ImageCreation(
        long_prompt,
        Models.ANIME_WAI_ILLUSTRIOUS,
        interaction=SimpleNamespace(user=SimpleNamespace(id=9, mention="<@9>"), guild_id=10),
    )
    card = build_generation_card(
        image,
        positive=long_prompt,
        negative="",
        gen_time=1.0,
        author_id=9,
        guild_id=10,
    )
    card.message = SimpleNamespace(edit=AsyncMock())

    _run(card.on_timeout())

    card.message.edit.assert_awaited_once_with(view=card)
    tips_items = [item for item in card.walk_children() if isinstance(item, ModelTipsButton)]
    regular_buttons = [item for item in card.walk_children() if isinstance(item, ui.Button)]
    assert len(tips_items) == 1
    assert tips_items[0].item.disabled is True
    assert tips_items[0].custom_id == f"imgtips:{Models.ANIME_WAI_ILLUSTRIOUS.value}"
    # 4 regular icon-only buttons + 1 ModelTipsButton = 5 total buttons.
    assert len(regular_buttons) == 4
    assert all(btn.disabled is True for btn in regular_buttons)

    # Confirm the disabled flag and custom_id end up in serialized component JSON.
    serialized_buttons = []
    for comp in card.to_components():
        if comp.get("type") == 1:
            serialized_buttons.extend(comp.get("components", []))
    assert len(serialized_buttons) == 5
    assert all(btn.get("disabled") is True for btn in serialized_buttons)
    tips_json = [
        btn
        for btn in serialized_buttons
        if btn.get("custom_id") == f"imgtips:{Models.ANIME_WAI_ILLUSTRIOUS.value}"
    ]
    assert len(tips_json) == 1


def test_tips_button_keeps_custom_id_template_and_is_icon_only():
    for model in Models:
        card = build_generation_card(
            ImageCreation("a cat", model),
            positive="a cat",
            negative="",
            gen_time=1.0,
            author_id=1,
            guild_id=1,
        )
        tips = _find_button(card, "Tips")
        assert isinstance(tips, ModelTipsButton)
        assert tips.custom_id == f"imgtips:{model.value}"
        assert tips.item.label is None
        assert str(tips.item.emoji) == "💡"
        assert ModelTipsButton.__discord_ui_compiled_template__.fullmatch(tips.custom_id) is not None


def test_mts_and_slash_post_paths_send_view_and_file_without_content(monkeypatch):
    # 1. MTS image jobs post path
    mts_channel = _fake_channel()
    mts_creation = ImageCreation(
        "a cozy lantern",
        Models.ONE_OBSESSION_ANIMA,
        guild_id=10,
        generation_settings={"seed": 31415},
    )
    job = mts_image_jobs.GenerateJob(
        kind="generate",
        prompts=("a cozy lantern",),
        model=Models.ONE_OBSESSION_ANIMA,
        width=None,
        height=None,
        title="Party Time",
        caption="Round 1",
        channel_id=1,
    )
    generated = [
        mts_image_jobs.GeneratedImage(
            name="job-1.png",
            png_bytes=_png_bytes(128, 128),
            creation=mts_creation,
            positive="a cozy lantern",
            negative="",
            gen_time=2.5,
        )
    ]

    _run(mts_image_jobs.post_generated_images(mts_channel, job, generated))
    assert len(mts_channel.calls) == 1
    mts_call = mts_channel.calls[0]
    assert "content" not in mts_call
    assert isinstance(mts_call["view"], PromptDetailButton)
    assert mts_call["view"].has_components_v2() is True
    assert mts_call["file"].filename == "generated.png"
    assert [item.media.url for item in _galleries(mts_call["view"])[0].items] == [
        "attachment://generated.png"
    ]
    mts_texts = [td.content for td in _text_displays(mts_call["view"])]
    mts_text = "\n".join(mts_texts)
    assert "Party Time" not in mts_text
    assert "Round 1" not in mts_text
    assert mts_texts[0] == "-# Requested by MTS Party Prompts · 🔵 One Obsession Anima"
    assert mts_texts[1] == "> -# a cozy lantern"
    assert "plain English" not in mts_text
    assert "seed 31415" not in mts_text

    # 2. Slash command post path
    monkeypatch.setattr("cogs.imagediffusion.comfy_client.is_comfy_running", lambda: True)

    class FakeModel:
        async def generate(self, image):
            image.generation_settings = {"seed": 271828, "width": 64, "height": 64}
            return ComfyOutput([PILImage.new("RGB", (64, 64), (5, 10, 15))]), "pos", "neg", 3.0

    slash_channel = _fake_channel()
    slash_image = ImageCreation(
        "a mossy bridge",
        Models.ANIME_WAI_ILLUSTRIOUS,
        interaction=SimpleNamespace(
            channel=slash_channel,
            user=SimpleNamespace(id=42, mention="<@42>"),
            guild_id=10,
        ),
    )
    cog = ImageDiffusion.__new__(ImageDiffusion)
    cog.models = {Models.ANIME_WAI_ILLUSTRIOUS: FakeModel()}
    cog.comfy_startup_error = None

    _run(ImageDiffusion._image_generation_interaction(cog, slash_image))
    assert len(slash_channel.calls) == 1
    slash_call = slash_channel.calls[0]
    assert "content" not in slash_call
    assert isinstance(slash_call["view"], PromptDetailButton)
    assert slash_call["view"].has_components_v2() is True
    assert slash_call["file"].filename == "generated.png"
    slash_texts = [td.content for td in _text_displays(slash_call["view"])]
    slash_text = "\n".join(slash_texts)
    assert slash_texts[0] == "-# Requested by <@42> · 🟠 WAI Illustrious"
    assert slash_texts[1] == "> -# a mossy bridge"
    assert "· tags" not in slash_text
    assert "seed 271828" not in slash_text


def test_generate_stores_generation_settings_with_workflow_seed(monkeypatch):
    png = _png_bytes(16, 16)
    submitted_prompts: list[dict] = []

    def fake_post_prompt(*, prompt, host, port):
        submitted_prompts.append(prompt)
        return {"prompt_id": "pid-1"}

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

    # 1. BaseComfyWorkflowModel (WAI Illustrious)
    monkeypatch.setattr("cogs.utils.image_models.random.getrandbits", lambda bits: 111222333)
    wai_model = ComfyWaiIllustriousModel()
    wai_model._ui_workflow_template = {
        "3": {
            "class_type": "KSampler",
            "inputs": {"seed": 0, "steps": 15, "cfg": 5, "sampler_name": "euler_ancestral", "scheduler": "normal"},
        },
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 1024, "height": 1024}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
    }
    wai_image = ImageCreation("1girl, solo", Models.ANIME_WAI_ILLUSTRIOUS)
    output, pos, neg, gen_time = _run(wai_model.generate(wai_image))
    assert len(output.images) == 1
    assert isinstance(gen_time, float)
    assert wai_image.generation_settings is not None
    assert wai_image.generation_settings["seed"] == 111222333
    assert submitted_prompts[-1]["3"]["inputs"]["seed"] == 111222333

    # 2. ComfyKrea2TurboModel
    monkeypatch.setattr("cogs.utils.image_models.random.getrandbits", lambda bits: 444555666)
    krea_model = ComfyKrea2TurboModel()
    krea_model._ui_workflow_template = {
        "3": {
            "class_type": "KSampler",
            "inputs": {"seed": 0, "steps": 8, "cfg": 1, "sampler_name": "euler", "scheduler": "simple"},
        },
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": 1024, "height": 1024}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
    }
    krea_image = ImageCreation("a lighthouse", Models.KREA2_TURBO)
    output, pos, neg, gen_time = _run(krea_model.generate(krea_image))
    assert len(output.images) == 1
    assert krea_image.generation_settings is not None
    assert krea_image.generation_settings["seed"] == 444555666
    assert submitted_prompts[-1]["3"]["inputs"]["seed"] == 444555666

    # 3. ComfyKrea2IdentityEditModel
    monkeypatch.setattr("cogs.utils.image_models.random.getrandbits", lambda bits: 777888999)
    edit_model = ComfyKrea2IdentityEditModel()
    edit_model._ui_workflow_template = {
        "53": {
            "class_type": "KSampler",
            "inputs": {"seed": 0, "steps": 8, "cfg": 1, "sampler_name": "euler", "scheduler": "simple"},
        },
        "72": {"class_type": "LoadImage", "inputs": {"image": "example.png"}},
        "79": {"class_type": "Krea2EditModelPatch", "inputs": {"ref_boost": 2.0}},
        "82": {"class_type": "EmptySD3LatentImage", "inputs": {"width": 1024, "height": 1024}},
        "84": {"class_type": "Krea2EditGroundedEncode", "inputs": {"prompt": ""}},
        "85": {"class_type": "Krea2EditGroundedEncode", "inputs": {"prompt": ""}},
    }
    edit_image = ImageCreation(
        "give her a red scarf",
        Models.KREA2_IDENTITY_EDIT,
        source_image_bytes=png,
    )
    output, pos, neg, gen_time = _run(edit_model.generate(edit_image))
    assert len(output.images) == 1
    assert edit_image.generation_settings is not None
    assert edit_image.generation_settings["seed"] == 777888999
    assert submitted_prompts[-1]["53"]["inputs"]["seed"] == 777888999


def test_prompt_card_preview_chars_is_300_and_word_boundary():
    assert PROMPT_CARD_PREVIEW_CHARS == 300
    words = [f"lantern{i}" for i in range(45)]
    prompt = " ".join(words)
    assert len(prompt) > 300
    card = build_generation_card(
        ImageCreation(prompt, Models.KREA2_TURBO),
        positive=prompt,
        negative="",
        gen_time=1.0,
        author_id=1,
        guild_id=1,
    )
    assert _sections(card) == []
    prompt_td = _text_displays(card)[1]
    assert prompt_td.content.startswith("> -# ")
    assert not prompt_td.content.startswith(">>> ")
    body = prompt_td.content[5:]
    assert len(body) <= 300
    assert body.endswith("…")
    assert body[:-1].split()[-1] in words


def test_strip_prompt_boilerplate_case_insensitive_whole_tag_and_fallback():
    prompt = (
        "  ((Masterpiece))., (Best Quality), [ABSURDRES], score_9, score_8_up, "
        "1girl, two adult women, mature man, solo, "
        "a girl in a red dress, moonlit street, cherry blossoms, "
        "Highly Detailed Anime Illustration, official art, mature features"
    )
    stripped = strip_prompt_boilerplate(prompt)
    assert stripped == "a girl in a red dress, moonlit street, cherry blossoms"

    # Whole-tag rule preserves scene tags containing subject words.
    scene = "one adult woman holding an umbrella, 1boy sitting on a bench"
    assert strip_prompt_boilerplate(scene) == scene

    # Fallback to original prompt when everything is boilerplate.
    only_boilerplate = "masterpiece, best quality, 1girl, solo, score_9"
    assert strip_prompt_boilerplate(only_boilerplate) == only_boilerplate


def test_strip_prompt_boilerplate_strips_standalone_newest_only():
    assert strip_prompt_boilerplate("1girl, newest, sunset") == "sunset"
    assert strip_prompt_boilerplate("a girl in a red dress, NEWEST") == "a girl in a red dress"
    assert strip_prompt_boilerplate("newest, cozy lantern, Newest, moonlit street, newest") == (
        "cozy lantern, moonlit street"
    )
    assert strip_prompt_boilerplate("newest style, newestfriend, a cat") == (
        "newest style, newestfriend, a cat"
    )
    assert strip_prompt_boilerplate("newest") == "newest"

    card = build_generation_card(
        ImageCreation("1girl, newest, cozy lantern, NEWEST", Models.ANIME_WAI_ILLUSTRIOUS),
        positive="pos",
        negative="neg",
        gen_time=1.0,
        author_id=1,
        guild_id=1,
    )
    assert _text_displays(card)[1].content == "> -# cozy lantern"


def test_boilerplate_stripped_in_preview_and_full_prompt_in_settings_embed():
    short_prompt = "masterpiece, best quality, 1girl, solo, cozy lantern in a forest"
    assert len(short_prompt) < PROMPT_CARD_PREVIEW_CHARS
    card = build_generation_card(
        ImageCreation(short_prompt, Models.ANIME_WAI_ILLUSTRIOUS),
        positive="pos",
        negative="neg",
        gen_time=1.2,
        author_id=1,
        guild_id=1,
    )
    assert _find_button(card, "Show full prompt") is None
    assert _sections(card) == []
    assert _text_displays(card)[1].content == "> -# cozy lantern in a forest"

    async def scenario():
        click_settings = _fake_interaction(user_id=12)
        await _find_button(card, "Settings").callback(click_settings)
        embed = click_settings.response.send_message.await_args.kwargs["embed"]
        fields = {f.name: f.value for f in embed.fields}
        assert fields["User Prompt"] == short_prompt

    _run(scenario())


def test_header_requester_formatting_and_no_style_suffix():
    for model in Models:
        style = get_model_card_style(model)
        header = format_card_header(ImageCreation("a cat", model))
        if is_edit_model(model):
            assert header == f"-# **Edit** · {style.emoji} {style.display_name}"
        else:
            assert header == f"-# {style.emoji} {style.display_name}"
        assert "· tags" not in header
        assert "· plain English" not in header

    halloween_style = get_model_card_style(Models.KREA2_IDENTITY_EDIT)
    halloween_header = format_card_header(
        ImageCreation("a cat", Models.KREA2_IDENTITY_EDIT, retain_source=True)
    )
    assert (
        halloween_header
        == f"-# **Halloweenify** · {halloween_style.emoji} {halloween_style.display_name}"
    )
    assert "· tags" not in halloween_header
    assert "· plain English" not in halloween_header

    mts_header = format_card_header(
        ImageCreation("a cat", Models.ONE_OBSESSION_ANIMA),
        attribution="Requested by MTS Party Prompts",
    )
    assert mts_header == "-# Requested by MTS Party Prompts · 🔵 One Obsession Anima"

    edit_header = format_card_header(
        ImageCreation(
            "add sunglasses",
            Models.KREA2_IDENTITY_EDIT,
            interaction=SimpleNamespace(user=SimpleNamespace(mention="<@9>")),
        )
    )
    assert edit_header == "-# **Edit** — Requested by <@9> · ⚪ Identity Edit"


def test_quoted_subtext_preview_250_chars_not_truncated_and_multiline_collapses_to_one_line():
    prompt_250 = " ".join(f"token{i}" for i in range(28))
    assert 160 < len(prompt_250) < PROMPT_CARD_PREVIEW_CHARS

    multiline_prompt = (
        f"masterpiece, best quality, 1girl, solo, {prompt_250}  \n\n\t  second line of prompt\r\nthird line"
    )
    user = SimpleNamespace(id=33, mention="<@33>")
    card = build_generation_card(
        ImageCreation(
            multiline_prompt,
            Models.ANIME_WAI_ILLUSTRIOUS,
            interaction=SimpleNamespace(user=user, guild_id=10),
        ),
        positive="pos",
        negative="neg",
        gen_time=1.0,
        author_id=33,
        guild_id=10,
    )

    tds = _text_displays(card)
    assert len(tds) == 3
    header_td, prompt_td, tip_td = tds

    assert header_td.content == "-# Requested by <@33> · 🟠 WAI Illustrious"
    assert prompt_td.content.startswith("> -# ")
    assert not prompt_td.content.startswith(">>> ")
    assert "\n" not in prompt_td.content
    assert prompt_td.content == f"> -# {prompt_250} second line of prompt third line"
    assert "Requested by" not in prompt_td.content
    assert "WAI Illustrious" not in prompt_td.content
    assert "follows tags better than sentences" not in prompt_td.content
    assert tip_td.content == "-# 💡 WAI follows tags better than sentences. Tap the 💡 button for examples."


def test_quoted_subtext_preview_respects_4000_char_budget_with_multiline_prompt():
    multiline_prompt = "\n".join(f"line {i} " + ("word " * 12) for i in range(6))
    huge_prefix = "Prefix line\n" * 400
    card = build_generation_card(
        ImageCreation(
            multiline_prompt,
            Models.ANIME_WAI_ILLUSTRIOUS,
            interaction=SimpleNamespace(user=SimpleNamespace(id=8, mention="<@8>"), guild_id=10),
        ),
        positive="pos",
        negative="",
        gen_time=2.0,
        author_id=8,
        guild_id=10,
        content_prefix=huge_prefix,
    )

    assert total_text_display_chars(card) <= DISCORD_V2_MAX_TEXT_CHARS
    tds = _text_displays(card)
    assert len(tds) == 4
    assert tds[0].content == "-# Requested by <@8> · 🟠 WAI Illustrious"
    assert tds[1].content.startswith("-# Prefix line")
    assert tds[2].content.startswith("> -# ")
    assert "\n" not in tds[2].content
    assert ">>> " not in tds[2].content
    preview_body = tds[2].content[5:]
    assert len(preview_body) <= PROMPT_CARD_PREVIEW_CHARS
    assert tds[3].content.startswith("-# 💡 ")
