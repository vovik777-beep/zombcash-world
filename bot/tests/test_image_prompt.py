import asyncio
import unittest
from unittest.mock import patch

from bot.image_prompt import SUPPORTED_STYLES, build_image_prompt
from bot.image_service import generate_zombiecash_image


class ImagePromptTests(unittest.TestCase):
    def test_all_original_styles_build_distinct_prompts(self):
        self.assertEqual(SUPPORTED_STYLES, {"HORROR", "CARTOON", "PHOTO_PINUP"})
        for style in SUPPORTED_STYLES:
            with self.subTest(style=style):
                prompt, scene = build_image_prompt(style)
                self.assertTrue(prompt.startswith("Create a completely new original ZombieCash"))
                self.assertTrue(scene)
                self.assertIn("Scene: " + scene, prompt)
                self.assertIn("ZombieCash branding", prompt)

    def test_after_dark_is_cinematic_three_state_viking_ninja_editorial(self):
        prompt, scene = build_image_prompt("PHOTO_PINUP")
        self.assertTrue(scene)
        self.assertIn("UNDEAD AFTER DARK", prompt)
        self.assertIn("VIKING GODDESSES & ASIAN NINJAS", prompt)
        self.assertIn("HUMAN, TRANSITION and ZOMBIE", prompt)
        self.assertIn("same heroine", prompt)
        self.assertIn("adult 25+", prompt)
        self.assertIn("bare legs", prompt)
        self.assertIn("translucent lace", prompt)
        self.assertIn("opaque fabric", prompt)
        self.assertIn("three-panel", prompt)
        self.assertIn("action film", prompt)

    def test_after_dark_scene_and_wardrobe_subcategories_match(self):
        for _ in range(40):
            prompt, scene = build_image_prompt("PHOTO_PINUP")
            wardrobe = prompt.split("Wardrobe variation for this image: ", 1)[1].split(". ", 1)[0].lower()
            scene_lower = scene.lower()
            # Ignore the shared editorial heading when identifying the actual scene culture.
            scene_detail = scene.split(": ", 1)[-1].lower()
            if "viking goddesses & asian ninjas" in scene_lower:
                self.assertIn("viking goddesses & asian ninjas", wardrobe)
                if any(term in scene_detail for term in ("kunoichi", "ninja", "japanese", "korean", "chinese", "blade dancer")):
                    self.assertTrue(any(term in wardrobe for term in ("kunoichi", "ninja")))
                elif any(term in scene_detail for term in ("shieldmaiden", "viking", "norse", "scandinavian", "icelandic", "berserker")):
                    self.assertTrue(any(term in wardrobe for term in ("shieldmaiden", "scandinavian", "icelandic")))
            else:
                self.assertIn("cinematic heroine", scene_lower)
                self.assertIn("cinematic heroine", wardrobe)

    def test_horror_keeps_live_action_and_no_children_constraint(self):
        prompt, scene = build_image_prompt("HORROR")
        self.assertTrue(scene)
        self.assertIn("maximum photorealism", prompt)
        self.assertIn("No nudity, sexual violence, children", prompt)

    def test_cartoon_keeps_comedy_visual_direction(self):
        prompt, scene = build_image_prompt("CARTOON")
        self.assertTrue(scene)
        self.assertIn("beautiful premium animated comedy art", prompt)
        self.assertIn("one instantly readable visual gag", prompt)

    def test_unknown_style_rejected(self):
        with self.assertRaises(ValueError):
            build_image_prompt("UNKNOWN")


class ImageServiceTests(unittest.TestCase):
    def test_returns_bytesio_with_scene_and_filename(self):
        async def fake_client(prompt, key):
            self.assertIn("Create a completely new original ZombieCash", prompt)
            self.assertEqual(key, "test-key")
            return b"jpeg-bytes", 123

        image = asyncio.run(generate_zombiecash_image(
            "HORROR", api_key="test-key",
            memory_guard=lambda: None,
            image_client=fake_client,
        ))
        self.assertEqual(image.getvalue(), b"jpeg-bytes")
        self.assertEqual(image.name, "zombcash_meme.jpg")
        self.assertTrue(image.zombcash_scene)
        image.close()

    def test_memory_guard_runs_before_provider(self):
        called = []
        async def fake_client(prompt, key):
            called.append(True)
            return b"image", 1

        def blocked():
            raise RuntimeError("memory guard blocked")

        with self.assertRaisesRegex(RuntimeError, "memory guard blocked"):
            asyncio.run(generate_zombiecash_image(
                "HORROR", api_key="test-key",
                memory_guard=blocked, image_client=fake_client,
            ))
        self.assertEqual(called, [])

    def test_missing_api_key_rejected(self):
        with patch.dict("os.environ", {"POLLINATIONS_API_KEY": ""}):
            with self.assertRaisesRegex(RuntimeError, "POLLINATIONS_API_KEY"):
                asyncio.run(generate_zombiecash_image("HORROR", api_key=""))


if __name__ == "__main__":
    unittest.main()
