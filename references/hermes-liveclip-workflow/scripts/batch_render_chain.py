"""Retired historical entry point; use the current LiveClip controller."""
import sys


def main():
    print("This historical batch renderer is retired. In D:/ai/liveclip, use "
          "liveclip.ps1 next or prepare-render and execute the returned actions. "
          "No batch, file, or remote record was changed.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
