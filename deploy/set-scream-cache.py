"""Apply the lab's conversation cache settings to a generated Scream profile."""

import argparse
import json
from pathlib import Path
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--executable", type=Path)
    options = parser.parse_args()

    profile_path = options.profile
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    arguments = profile["args"]
    arguments[arguments.index("--conversation-cache-mib") + 1] = "6656"
    if "--idle-park-seconds" in arguments:
        arguments[arguments.index("--idle-park-seconds") + 1] = "600"
    else:
        arguments.extend(("--idle-park-seconds", "600"))
    if options.executable:
        profile["exe"] = str(options.executable.resolve(strict=True))

    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=profile_path.parent, delete=False
    ) as stream:
        temp_path = Path(stream.name)
        try:
            json.dump(profile, stream, indent=2)
            stream.write("\n")
            stream.close()
            temp_path.replace(profile_path)
        finally:
            temp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
