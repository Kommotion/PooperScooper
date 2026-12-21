"""Tests for model tips, default model selection, ModelTipsButton, and generation settings logging."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from cogs.imagediffusion import (
    ImageDiffusion,
    ImageGenPrefView,
    ModelTipsButton,
    PromptDetailButton,
)
from cogs.utils.image_model_tips import (
    DEFAULT_MODEL_CARD_STYLE,
    MODEL_CARD_STYLES,
    MODEL_STYLE,
    MODEL_TIPS,
    PICKER_MODELS,
    PLAIN,
    TAGS,
    TIPS_FALLBACK,
    get_model_card_style,
    get_model_tips,
    is_tag_style_model,
    model_style_label,
    picker_description,
    picker_label,
)
from cogs.utils.image_models import (
    DEFAULT_IMAGE_MODEL,
    ImageCreation,
    Models,
    extract_generation_settings,
    format_generation_log,
)


def _fake_interaction():
    response = SimpleNamespace(
        is_done=lambda: False,
        send_message=AsyncMock(),
    )
    return SimpleNamespace(response=response, followup=SimpleNamespace(send=AsyncMock()))


def test_default_model_is_one_obsession_anima_and_first_in_picker_and_choices():
    assert DEFAULT_IMAGE_MODEL is Models.ONE_OBSESSION_ANIMA

    generate = ImageDiffusion.imagegen_group.get_command("generate")
    choices = generate.get_parameter("model").choices
    assert choices[0].value == Models.ONE_OBSESSION_ANIMA.value
    assert choices[0].name == picker_label(Models.ONE_OBSESSION_ANIMA)

    view = ImageGenPrefView(None)
    assert view.model is Models.ONE_OBSESSION_ANIMA
    assert view.model_select.options[0].value == Models.ONE_OBSESSION_ANIMA
    assert view.model_select.options[0].default is True


def test_every_picker_model_has_style_and_tips():
    seen_tips: set[str] = set()
    seen_bodies: set[str] = set()
    seen_colors: set[int] = set()

    for model in Models:
        assert model in MODEL_STYLE
        assert MODEL_STYLE[model] in {TAGS, PLAIN}
        assert model in MODEL_CARD_STYLES
        card_style = get_model_card_style(model)
        assert isinstance(card_style.accent_color, int)
        assert card_style.accent_color not in seen_colors
        seen_colors.add(card_style.accent_color)
        assert card_style.emoji
        assert card_style.display_name
        assert card_style.short_name

        assert model.value in MODEL_TIPS
        tips = get_model_tips(model)
        assert tips != TIPS_FALLBACK
        assert 0 < len(tips) < 1500
        assert tips not in seen_tips
        seen_tips.add(tips)

        # Strip the model header line so distinctness proves no shared generic template.
        body = "\n".join(tips.splitlines()[1:]).strip()
        assert body not in seen_bodies
        seen_bodies.add(body)

        # Mobile-friendly: examples are quoted lines and inline code stays short.
        assert any(line.startswith("> ") for line in tips.splitlines())
        for code_span in re.findall(r"`([^`]+)`", tips):
            assert len(code_span) <= 25

    for model, _, _ in PICKER_MODELS:
        assert model in MODEL_STYLE
        assert model.value in MODEL_TIPS

    assert get_model_card_style(Models.ANIME_WAI_ILLUSTRIOUS).accent_color == 0xF28C28
    assert get_model_card_style(Models.ANIME_WAI_ILLUSTRIOUS).emoji == "🟠"
    assert get_model_card_style(None) == DEFAULT_MODEL_CARD_STYLE
    assert is_tag_style_model(Models.ANIME_WAI_ILLUSTRIOUS) is True
    assert is_tag_style_model(Models.ONE_OBSESSION_ILLUSTRIOUS) is True
    assert is_tag_style_model(Models.ONE_OBSESSION_ANIMA) is False
    assert model_style_label(Models.ANIME_WAI_ILLUSTRIOUS) == "tags"
    assert model_style_label(Models.ONE_OBSESSION_ANIMA) == "plain English"


def test_wai_and_anima_tips_content_and_fallback():
    wai_tips = get_model_tips(Models.ANIME_WAI_ILLUSTRIOUS)
    assert "`2girls`" in wai_tips
    assert "> 2 anime girls in hip hop outfits at a rap battle in a grunge restroom" in wai_tips
    assert "> 2girls, multiple girls, hip hop fashion, rap battle, grunge, restroom" in wai_tips

    anima_tips = get_model_tips(Models.ONE_OBSESSION_ANIMA)
    assert "plain english" in anima_tips.lower()
    assert "booru tags" in anima_tips.lower()

    for cfg1_model in (
        Models.KREA2_TURBO,
        Models.FLUX3_KLEIN_INT8,
        Models.REDCRAFT,
        Models.QWEN_IMAGE_21,
        Models.LUSTIFY,
        Models.KREA2_IDENTITY_EDIT,
        Models.KREA2_GENERAL_EDIT,
        Models.FLUX3_KLEIN_EDIT,
        Models.QWEN_IMAGE_21_EDIT,
    ):
        cfg1_tips = get_model_tips(cfg1_model).lower()
        assert "cfg 1" in cfg1_tips
        assert "negative" in cfg1_tips

    qwen_tips = get_model_tips(Models.QWEN_IMAGE_21).lower()
    assert "text" in qwen_tips
    assert "quotes" in qwen_tips

    edit_tips = get_model_tips(Models.KREA2_IDENTITY_EDIT).lower()
    assert "uploaded image" in edit_tips
    assert "instruction" in edit_tips

    assert get_model_tips("unknown_model_key") == TIPS_FALLBACK
    assert get_model_tips("") == TIPS_FALLBACK
    assert get_model_tips("   ") == TIPS_FALLBACK
    assert get_model_tips(None) == TIPS_FALLBACK


def test_model_tips_button_custom_id_round_trip_and_callback():
    for model in Models:
        button = ModelTipsButton(model)
        assert button.custom_id == f"imgtips:{model.value}"
        assert len(button.custom_id) <= 100
        match = ModelTipsButton.__discord_ui_compiled_template__.fullmatch(button.custom_id)
        assert match is not None

    async def scenario():
        original = ModelTipsButton(Models.ANIME_WAI_ILLUSTRIOUS)
        match = ModelTipsButton.__discord_ui_compiled_template__.fullmatch(original.custom_id)
        assert match is not None
        interaction = _fake_interaction()
        rebuilt = await ModelTipsButton.from_custom_id(interaction, original.item, match)
        assert rebuilt.model == Models.ANIME_WAI_ILLUSTRIOUS.value
        assert rebuilt.custom_id == f"imgtips:{Models.ANIME_WAI_ILLUSTRIOUS.value}"

        await rebuilt.callback(interaction)
        interaction.response.send_message.assert_awaited_once_with(
            get_model_tips(Models.ANIME_WAI_ILLUSTRIOUS),
            ephemeral=True,
        )

    asyncio.run(scenario())


def test_prompt_detail_button_has_five_buttons_and_all_disable_on_timeout():
    async def scenario():
        image = ImageCreation(prompt="a cat", model=Models.ONE_OBSESSION_ANIMA)
        view = PromptDetailButton(
            user_prompt="a cat",
            user_negative="",
            positive="a cat",
            negative="",
            image=image,
            author_id=123,
            gen_time=1.5,
            guild_id=456,
        )
        assert isinstance(view, discord.ui.LayoutView)
        assert view.has_components_v2() is True
        action_rows = [child for child in view.walk_children() if isinstance(child, discord.ui.ActionRow)]
        assert len(action_rows) == 1
        buttons = [
            (
                child.item.label if isinstance(child, ModelTipsButton) else child.label,
                str(child.item.emoji) if isinstance(child, ModelTipsButton) else str(child.emoji),
                child.item.style if isinstance(child, ModelTipsButton) else child.style,
            )
            for child in action_rows[0].children
        ]
        assert buttons == [
            (None, "🔁", discord.ButtonStyle.green),
            (None, "✏️", discord.ButtonStyle.blurple),
            (None, "⚙️", discord.ButtonStyle.secondary),
            (None, "💡", discord.ButtonStyle.secondary),
            (None, "🗑️", discord.ButtonStyle.red),
        ]

        await view.on_timeout()
        tips_children = [child for child in view.walk_children() if isinstance(child, ModelTipsButton)]
        other_buttons = [child for child in view.walk_children() if isinstance(child, discord.ui.Button)]
        assert len(tips_children) == 1
        assert tips_children[0].item.disabled is True
        assert tips_children[0].custom_id == f"imgtips:{Models.ONE_OBSESSION_ANIMA.value}"
        assert len(other_buttons) == 4
        assert all(child.disabled is True for child in other_buttons)

    asyncio.run(scenario())


def test_picker_labels_descriptions_and_prompt_describe_within_discord_limits():
    generate = ImageDiffusion.imagegen_group.get_command("generate")
    choices = generate.get_parameter("model").choices
    for choice in choices:
        assert len(choice.name) <= 100
        assert any(
            token in choice.name
            for token in ("(tags)", "(plain English)", "tags + English)")
        )

    view = ImageGenPrefView(None)
    for option in view.model_select.options:
        assert len(option.label) <= 100
        assert any(
            token in option.label
            for token in ("(tags)", "(plain English)", "tags + English)")
        )
        assert option.description is not None
        assert len(option.description) <= 100

    for model, _, _ in PICKER_MODELS:
        assert len(picker_label(model)) <= 100
        assert len(picker_description(model)) <= 100

    prompt_param = generate.get_parameter("prompt")
    assert len(prompt_param.description) <= 100


def test_extract_generation_settings_and_format_generation_log():
    workflow_api = {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 424242,
                "steps": 28,
                "cfg": 5.5,
                "sampler_name": "euler_ancestral",
                "scheduler": "karras",
            },
        },
        "5": {
            "class_type": "EmptyLatentImage",
            "inputs": {
                "width": 1024,
                "height": 1280,
            },
        },
    }
    settings = extract_generation_settings(workflow_api)
    assert settings == {
        "seed": 424242,
        "width": 1024,
        "height": 1280,
        "steps": 28,
        "cfg": 5.5,
        "sampler": "euler_ancestral",
        "scheduler": "karras",
    }

    line = format_generation_log(
        Models.ONE_OBSESSION_ANIMA,
        "two girls\nin a cafe",
        "blurry",
        settings,
    )
    assert "\n" not in line
    for expected in (
        "one_obsession_anima",
        "424242",
        "1024",
        "1280",
        "28",
        "5.5",
        "euler_ancestral",
        "karras",
        "two girls\\nin a cafe",
        "blurry",
    ):
        assert expected in line

    linked_workflow = {
        "3": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "noise_seed": ["99", 0],
                "steps": 16,
                "cfg": ["12", 0],
                "sampler_name": "euler",
                "scheduler": "simple",
            },
        },
    }
    linked_settings = extract_generation_settings(linked_workflow)
    assert linked_settings["seed"] is None
    assert linked_settings["cfg"] is None
    assert linked_settings["width"] is None
    assert linked_settings["height"] is None
    assert linked_settings["steps"] == 16
    assert linked_settings["sampler"] == "euler"
    assert linked_settings["scheduler"] == "simple"


def test_extract_generation_settings_follows_sampler_latent_link_and_fallbacks():
    # (a) KSampler linked to node 14 among three differing EmptyLatentImage nodes
    # (b) int link id [14, 0] and string link id ["14", 0] both match string node id "14"
    for link_id in (14, "14"):
        multi_latent_workflow = {
            "3": {
                "class_type": "KSampler",
                "inputs": {
                    "seed": 123,
                    "steps": 20,
                    "cfg": 7.0,
                    "sampler_name": "euler",
                    "scheduler": "normal",
                    "latent_image": [link_id, 0],
                },
            },
            "5": {
                "class_type": "EmptyLatentImage",
                "inputs": {"width": 1024, "height": 1024},
            },
            "14": {
                "class_type": "EmptyLatentImage",
                "inputs": {"width": 896, "height": 1152},
            },
            "15": {
                "class_type": "EmptyLatentImage",
                "inputs": {"width": 832, "height": 1216},
            },
        }
        settings = extract_generation_settings(multi_latent_workflow)
        assert settings["width"] == 896
        assert settings["height"] == 1152

    # (c) Sampler linked to a node without width and height returns None for both
    qwen_like_workflow = {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 77,
                "steps": 12,
                "cfg": 4.0,
                "sampler_name": "euler",
                "scheduler": "simple",
                "latent_image": ["21", 0],
            },
        },
        "21": {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "resolution": "1024x1024",
            },
        },
    }
    qwen_settings = extract_generation_settings(qwen_like_workflow)
    assert qwen_settings["width"] is None
    assert qwen_settings["height"] is None

    # (d) Single EmptyLatentImage with no link still returns its size via fallback
    fallback_workflow = {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": 99,
                "steps": 25,
                "cfg": 6.0,
                "sampler_name": "dpmpp_2m",
                "scheduler": "karras",
            },
        },
        "5": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": 768, "height": 1024},
        },
    }
    fallback_settings = extract_generation_settings(fallback_workflow)
    assert fallback_settings["width"] == 768
    assert fallback_settings["height"] == 1024
