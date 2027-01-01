# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

"""Stand in for the editor of `jj describe`, to set the message of several commits.

Usage: jj_describe_editor.py MESSAGES.json DESCRIPTIONS

`MESSAGES.json` maps commit ids to their new message. `DESCRIPTIONS` is the file
`jj describe` asks its editor to edit, in which a `JJ: describe <commit id> -------`
line starts the description of each commit.

The layout of `DESCRIPTIONS` is internal to `jj`. If it changes, this script
exits with an error and `Jujutsu.amend_commits` amends each commit on its own.
"""

from __future__ import annotations

import json
import re
import sys

HEADER = re.compile(r"^JJ: describe ([0-9a-f]+) -+$", re.M)
TRAILER = re.compile(r"[A-Za-z0-9-]+: ")


def add_trailers(message: str, description: str) -> str:
    """Add to `message` the trailers that `jj` appended to `description`.

    `jj` fills the description of a commit with the trailers of
    `templates.commit_trailers` that it lacks. They are added to `message` the
    way `jj describe --stdin` does it.
    """
    lines = [line for line in description.splitlines() if not line.startswith("JJ:")]
    paragraphs = "\n".join(lines).strip().split("\n\n")
    if len(paragraphs) < 2:
        return message

    message = message.rstrip("\n")
    message_lines = message.splitlines()
    missing = [
        line
        for line in paragraphs[-1].splitlines()
        if TRAILER.match(line) and line not in message_lines
    ]
    if not missing:
        return message

    # `jj` extends the trailers that end the message, or starts a paragraph.
    *body, last = message.split("\n\n")
    ends_with_trailers = body and all(TRAILER.match(line) for line in last.splitlines())
    return message + ("\n" if ends_with_trailers else "\n\n") + "\n".join(missing)


def main(messages_path: str, descriptions_path: str) -> None:
    with open(messages_path, encoding="utf-8") as f:
        messages: dict[str, str] = json.load(f)
    with open(descriptions_path, encoding="utf-8") as f:
        # A list of what comes before the first header, then the commit id and
        # the description of each commit. `jj describe` shortens the commit ids.
        _, *sections = HEADER.split(f.read())
    short_ids, descriptions = sections[::2], sections[1::2]

    if len(short_ids) != len(messages):
        sys.exit(f"Expected {len(messages)} commits to describe, not {short_ids}")

    described = []
    for short_id, description in zip(short_ids, descriptions, strict=True):
        matches = [
            message for node, message in messages.items() if node.startswith(short_id)
        ]
        if len(matches) != 1:
            sys.exit(f"Expected one message for the commit {short_id}")
        message = add_trailers(matches[0], description)
        described.append(f"JJ: describe {short_id} -------\n{message}\n")

    with open(descriptions_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(described))


if __name__ == "__main__":
    main(*sys.argv[1:])
