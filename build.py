#!/usr/bin/env python3
"""Build the Orca Cloud release files of LaneTag OrcaSync.

The plugin is one pure-Python file. Orca Cloud tells platform builds apart by the file
name suffix, so the same file is written once per target into dist/.

    python build.py                             # check the version, build dist/
    python build.py --tag v0.3.0                # ... and fail unless the tag matches it
    python build.py --plain notes.md out.txt    # release notes as plain text (the changelog)

Releasing: bump "# version = ..." and PLUGIN_VERSION in lanetag_orcasync.py, commit, then
publish a GitHub release v<version> (tools/release.sh does that).
.github/workflows/publish-orcacloud.yml then uploads it to Orca Cloud.
"""

import argparse
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE / "lanetag_orcasync.py"
DIST = HERE / "dist"
TARGETS = ("win_x86_64", "win_arm64", "linux_x86_64", "linux_arm64", "macosx_arm64", "macosx_x86_64")


def plugin_version() -> str:
    text = PLUGIN.read_text(encoding="utf-8")
    header = re.findall(r'^# version = "([^"]+)"$', text, re.M)
    const = re.findall(r'^PLUGIN_VERSION = "([^"]+)"$', text, re.M)
    if len(header) != 1 or len(const) != 1:
        sys.exit("error: expected one '# version = ...' header line and one PLUGIN_VERSION")
    if header[0] != const[0]:
        sys.exit("error: header version %s != PLUGIN_VERSION %s" % (header[0], const[0]))
    return header[0]


def plain_text(md: str) -> str:
    """Orca Cloud shows the changelog as plain text: no Markdown marks, one line per item."""
    out = []
    for line in md.splitlines():
        s = line.strip()
        if not s:
            if out and out[-1]:
                out.append("")
            continue
        if s.startswith("#"):
            s = s.lstrip("#").strip() + ":"
        elif s.startswith(("- ", "* ")):
            s = "- " + s[2:].strip()
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)     # [text](url) -> text
        s = re.sub(r"(\*\*|__|`)", "", s)                   # bold, code marks
        s = re.sub(r"<!--.*?-->", "", s)
        out.append(s)
    return "\n".join(out).strip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", help="fail unless this tag is v<plugin version>")
    parser.add_argument("--plain", nargs=2, metavar=("IN", "OUT"), help="convert release notes to plain text")
    args = parser.parse_args()
    if args.plain:
        src, dst = args.plain
        Path(dst).write_text(plain_text(Path(src).read_text(encoding="utf-8")), encoding="utf-8")
        return
    version = plugin_version()
    if args.tag is not None and args.tag != "v" + version:
        sys.exit("error: tag %r does not match plugin version %s (expected v%s)" % (args.tag, version, version))
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir()
    for target in TARGETS:
        out = DIST / ("lanetag_orcasync_%s.py" % target)
        shutil.copyfile(PLUGIN, out)
        print("built %s" % out.relative_to(HERE))
    print("version %s" % version)


if __name__ == "__main__":
    main()
