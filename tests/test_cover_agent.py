import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from PIL import Image

from pipeline.correction_lexicon import build_snapshot

from pipeline.cover_agent import (
    assembled_text,
    build_bg01_plate_prompt,
    build_prompt,
    prepare,
    qa,
    strip_management_prefix,
    validate_item,
)
from pipeline.cover import _asset_download_value


class CoverAgentTests(unittest.TestCase):
    def setUp(self):
        lexicon = build_snapshot(
            [("lex-1", "玄学", "Xuan学", "发布文案")], fetched_at="test")
        self.lexicon_patch = patch(
            "pipeline.cover_agent.load_publish_lexicon", return_value=lexicon)
        self.lexicon_patch.start()
        self.addCleanup(self.lexicon_patch.stop)

    def test_recovery_keeps_base64_distinct_from_relative_url(self):
        self.assertEqual(_asset_download_value({"b64_json": "YWJj"}), "YWJj")
        self.assertTrue(_asset_download_value({"url": "/asset.png"}).endswith("/asset.png"))

    def test_management_prefix_is_not_rendered(self):
        self.assertEqual(strip_management_prefix("D10｜讨厌线下"), "讨厌线下")

    def test_semantic_layers_must_restore_exact_title(self):
        item = {
            "index": 2,
            "title": "D2｜从300块到5位数，我做对了什么",
            "leading": "从",
            "rear": "300块",
            "connector": "到",
            "frontLines": ["5位数，", "我做对了什么"],
        }
        validate_item(item)
        self.assertEqual(assembled_text(item), "从300块到5位数，我做对了什么")

    def test_mismatch_is_rejected(self):
        item = {
            "index": 2,
            "title": "D2｜从300块到5位数，我做对了什么",
            "rear": "300块",
            "connector": "到",
            "frontLines": ["5位数"],
        }
        with self.assertRaises(ValueError):
            validate_item(item)

    def test_bg01_contract_requires_four_topic_glyphs_and_exact_title(self):
        item = {
            "index": 4,
            "title": "D4｜大型发售做不成的根本原因",
            "topicGlyphs": "大型发售",
            "hookLines": ["做不成的", "根本原因"],
            "supportingLine": "",
        }
        validate_item(item, "BG-01")
        self.assertEqual(assembled_text(item, "BG-01"), "大型发售做不成的根本原因")
        prompt = build_prompt(item, "BG-01")
        self.assertIn("strict 2x2 field", prompt)
        self.assertIn("upper-left 大", prompt)
        self.assertIn("upper-right 型", prompt)
        self.assertIn("lower-left 发", prompt)
        self.assertIn("lower-right 售", prompt)
        self.assertIn("central translucent play triangle", prompt)
        self.assertIn("82-92% of canvas width", prompt)
        self.assertIn("must not remain bright blue", prompt)
        self.assertNotIn("D4｜", prompt)

        plate_prompt = build_bg01_plate_prompt(item)
        self.assertIn("completely person-free", plate_prompt)
        self.assertIn("upper-left: 大", plate_prompt)
        self.assertIn("bottom 28%", plate_prompt)
        self.assertIn("No person, face, head", plate_prompt)
        self.assertNotIn("做不成的", plate_prompt)

    def test_bg01_rejects_non_four_glyph_topic(self):
        item = {
            "index": 4,
            "title": "D4｜大型做不成的根本原因",
            "topicGlyphs": "大型",
            "hookLines": ["做不成的", "根本原因"],
        }
        with self.assertRaises(ValueError):
            validate_item(item, "BG-01")

    def test_bg01_qa_enforces_hybrid_original_pixel_contract(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            output = root / "d04-local-result.png"
            Image.new("RGB", (1080, 1440), "black").save(output)
            output.with_suffix(".json").write_text(json.dumps({
                "layers": [
                    "api_person_free_rear_plate",
                    "warm_subject_rim",
                    "original_pixel_subject",
                    "local_foreground_hook",
                ],
                "person_repainted": False,
                "subject_rim_px": 4,
                "background_plate_requires_human_free_review": True,
                "hook": [
                    {"width_ratio": 0.88, "font_role": "bg01_serif"},
                    {"width_ratio": 0.87, "font_role": "bg01_serif"},
                ],
            }), encoding="utf-8")
            tasks = root / "cover-tasks.json"
            tasks.write_text(json.dumps({
                "template": "BG-01",
                "tasks": [{"template": "BG-01", "output": str(output)}],
            }), encoding="utf-8")

            report = qa(tasks)
            technical = report["tasks"][0]["technicalQa"]
            self.assertTrue(technical["pass"])
            self.assertTrue(technical["localCompositionAudit"]["pass"])
            self.assertIn(
                "API rear plate contains no person, silhouette, or mannequin",
                technical["requiresHumanReview"],
            )

    def test_sh01_contract_uses_four_glyph_label_and_exact_full_subtitle(self):
        item = {
            "index": 8,
            "title": "D8｜给不想做管理的创业者一个忠告",
            "heroLabel": "管理忠告",
            "subtitleLines": ["给不想做管理的创业者", "一个忠告"],
        }
        validate_item(item, "SH-01")
        self.assertEqual(assembled_text(item, "SH-01"), "给不想做管理的创业者一个忠告")
        prompt = build_prompt(item, "SH-01")
        self.assertIn("exactly four enormous hero-label glyphs", prompt)
        self.assertIn("5px at final 1080px", prompt)
        self.assertIn("2-4 small hand-drawn green accent graphics", prompt)
        self.assertIn("no letters, numbers, pseudo-text", prompt)
        self.assertIn("reference contamination", prompt)
        self.assertNotIn("D8｜", prompt)

    def test_sh01_rejects_non_four_glyph_hero_label(self):
        item = {
            "index": 8,
            "title": "D8｜给不想做管理的创业者一个忠告",
            "heroLabel": "管理",
            "subtitleLines": ["给不想做管理的创业者", "一个忠告"],
        }
        with self.assertRaises(ValueError):
            validate_item(item, "SH-01")

    def test_sh01_hero_label_is_additional_approved_copy(self):
        item = {
            "index": 8,
            "title": "D8｜给不想做管理的创业者一个忠告",
            "heroLabel": "管理忠告",
            "subtitleLines": ["给不想做管理的创业者", "一个忠告"],
        }
        prompt = build_prompt(item, "SH-01")
        self.assertIn("approved four-character semantic summary", prompt)
        self.assertIn("complete Feishu title", prompt)

    def test_reference_master_is_calibration_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            master = root / "master.png"
            identity = root / "identity.jpg"
            Image.new("RGB", (30, 40), "black").save(master)
            Image.new("RGB", (30, 40), "white").save(identity)
            plan = {
                "template": "BG-01",
                "mode": "calibration",
                "visualMasterStatus": "reference",
                "visualMaster": str(master),
                "identitySource": str(identity),
                "items": [{
                    "index": 4,
                    "title": "D4｜大型发售做不成的根本原因",
                    "topicGlyphs": "大型发售",
                    "hookLines": ["做不成的", "根本原因"],
                    "supportingLine": "",
                }],
            }
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
            report = prepare(plan_path, root / "tasks")
            self.assertFalse(report["productionEligible"])
            self.assertTrue(report["requestPolicy"]["preparedLocallyOnly"])

    def test_reference_master_cannot_claim_production(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            plan_path = root / "plan.json"
            plan_path.write_text(json.dumps({
                "template": "SH-01",
                "mode": "production",
                "visualMasterStatus": "reference",
                "visualMaster": "unused.png",
                "identitySource": "unused.jpg",
                "items": [],
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                prepare(plan_path, root / "tasks")


if __name__ == "__main__":
    unittest.main()
