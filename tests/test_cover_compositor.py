import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from pipeline.cover_compositor import (
    CANVAS_SIZE,
    ROOT,
    compose_cp01,
    compose_bg01,
    compose_sh01,
    verify_runtime,
)


class CoverCompositorTests(unittest.TestCase):
    def test_runtime_assets_are_inside_project(self):
        report = verify_runtime(full_hash=False)
        self.assertTrue(report["portable"])
        self.assertFalse(Path(report["model"]).is_absolute())
        self.assertFalse(Path(report["font"]).is_absolute())
        self.assertFalse(Path(report["display_font"]).is_absolute())
        self.assertFalse(Path(report["serif_font"]).is_absolute())
        self.assertTrue((ROOT / report["model"]).is_file())
        self.assertTrue((ROOT / report["font"]).is_file())
        self.assertTrue((ROOT / report["display_font"]).is_file())
        self.assertTrue((ROOT / report["serif_font"]).is_file())

    def test_cp01_is_deterministic_and_all_text_stays_in_canvas(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            subject_path = temp / "subject.png"
            output_path = temp / "cover.png"
            subject = Image.new("RGBA", (360, 700), (0, 0, 0, 0))
            draw = ImageDraw.Draw(subject)
            draw.ellipse((90, 10, 270, 190), fill=(220, 170, 130, 255))
            draw.rectangle((70, 170, 290, 700), fill=(20, 20, 25, 255))
            subject.save(subject_path)

            report = compose_cp01(subject_path, output_path)
            self.assertEqual(report["layers"], [
                "background", "rear_title", "original_subject", "front_title"
            ])
            self.assertFalse(report["person_repainted"])
            with Image.open(output_path) as rendered:
                self.assertEqual(rendered.size, CANVAS_SIZE)
            for entry in report["text"]:
                left, top, right, bottom = entry["bbox"]
                self.assertGreaterEqual(left, 0)
                self.assertGreaterEqual(top, 0)
                self.assertLessEqual(right, CANVAS_SIZE[0])
                self.assertLessEqual(bottom, CANVAS_SIZE[1])

    def test_sh01_preserves_subject_and_fits_each_subtitle_independently(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            subject_path = temp / "subject.png"
            output_path = temp / "cover.png"
            subject = Image.new("RGBA", (360, 700), (0, 0, 0, 0))
            draw = ImageDraw.Draw(subject)
            draw.ellipse((90, 10, 270, 190), fill=(220, 170, 130, 255))
            draw.rectangle((70, 170, 290, 700), fill=(20, 20, 25, 255))
            subject.save(subject_path)

            report = compose_sh01(
                subject_path,
                output_path,
                hero_label="管理忠告",
                subtitle_lines=("给不想做管理的创业者", "一个忠告"),
            )

            self.assertFalse(report["person_repainted"])
            self.assertIn("original_pixel_subject", report["layers"])
            self.assertEqual(report["subject_outline_px"], 5)
            with Image.open(output_path) as rendered:
                self.assertEqual(rendered.size, CANVAS_SIZE)

            first_subtitle, second_subtitle = report["text"][1:]
            self.assertEqual(report["text"][0]["font_role"], "sh01_display")
            self.assertEqual(report["text"][0]["gradient_scope"], "glyph_bbox")
            self.assertGreaterEqual(first_subtitle["width_ratio"], 0.86)
            self.assertGreaterEqual(second_subtitle["width_ratio"], 0.86)
            self.assertGreater(
                second_subtitle["font_size"], first_subtitle["font_size"]
            )
            for entry in report["text"]:
                left, top, right, bottom = entry["bbox"]
                self.assertGreaterEqual(left, 0)
                self.assertGreaterEqual(top, 0)
                self.assertLessEqual(right, CANVAS_SIZE[0])
                self.assertLessEqual(bottom, CANVAS_SIZE[1])

    def test_bg01_uses_original_subject_and_local_independent_hook_lines(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            background_path = temp / "background.png"
            subject_path = temp / "subject.png"
            output_path = temp / "cover.png"
            Image.new("RGB", CANVAS_SIZE, (18, 10, 4)).save(background_path)
            subject = Image.new("RGBA", (360, 700), (0, 0, 0, 0))
            draw = ImageDraw.Draw(subject)
            draw.ellipse((90, 10, 270, 190), fill=(220, 170, 130, 255))
            draw.rectangle((70, 170, 290, 700), fill=(20, 20, 25, 255))
            subject.save(subject_path)

            report = compose_bg01(
                background_path,
                subject_path,
                output_path,
                hook_lines=("做不成的", "根本原因"),
            )
            self.assertFalse(report["person_repainted"])
            self.assertIn("original_pixel_subject", report["layers"])
            self.assertIn("local_foreground_hook", report["layers"])
            self.assertEqual(report["subject_rim_px"], 4)
            self.assertEqual(len(report["hook"]), 2)
            for entry in report["hook"]:
                self.assertEqual(entry["font_role"], "bg01_serif")
                self.assertGreaterEqual(entry["width_ratio"], 0.82)
                self.assertLessEqual(entry["width_ratio"], 0.92)


if __name__ == "__main__":
    unittest.main()
