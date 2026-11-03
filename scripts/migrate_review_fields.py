"""Add the two compact AI review columns; does not update any records."""
from pathlib import Path
import argparse
import os
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--config-from", type=Path,
                        help="Read Feishu settings from an existing project .env, without copying or printing secrets")
    args = parser.parse_args()
    if args.config_from:
        from pipeline.config import read_env_file
        values = {**read_env_file(args.config_from), **read_env_file(Path(str(args.config_from) + ".local"))}
        for key, value in values.items():
            if key.startswith("LIVECLIP_FEISHU_"):
                os.environ[key] = value
            elif key.startswith("FEISHU_"):
                os.environ["LIVECLIP_" + key] = value
        from pipeline import config
        config.load_dotenv()
    from pipeline.feishu_sync import cmd_ai_review_schema
    return cmd_ai_review_schema(args.apply)


if __name__ == "__main__":
    raise SystemExit(main())
