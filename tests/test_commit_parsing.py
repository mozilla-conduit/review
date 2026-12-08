# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

import unittest

from mozphab import helpers
from mozphab.commands import submit
from mozphab.commits import Commit


class CommitParsing(unittest.TestCase):
    def assertParsed(self, result, parsed):
        assert {"request": result[0], "granted": result[1]} == parsed

    def test_bug_id(self):
        parse = helpers.parse_bugs

        assert parse("bug 1") == ["1"]
        assert parse("bug 123456") == ["123456"]
        assert parse("testb=1234x") == []
        assert parse("ab4665521e2f") == []
        assert parse("Aug 2008") == []
        assert parse("GECKO_191a2_20080815_RELBRANCH") == []
        assert parse("12345 is a bug") == []
        assert parse(" bug   123456 whitespace!") == ["123456"]
        assert parse("bug 1 and bug 2") == ["1", "2"]
        assert parse("BUG 1 helper_bug2.html") == ["1", "2"]

    def test_reviewers(self):
        parse = helpers.parse_reviewers

        # first with r? reviewer request syntax
        self.assertParsed((["romulus"], []), parse("stuff; r?romulus"))
        self.assertParsed((["#romulus"], []), parse("stuff; r?#romulus"))
        self.assertParsed((["rom"], []), parse("stuff; r?rom#ulus"))
        self.assertParsed(
            (["romulus", "remus"], []), parse("stuff; r?romulus, r?remus")
        )
        self.assertParsed((["romulus", "remus"], []), parse("stuff; r?romulus,r?remus"))
        self.assertParsed((["romulus", "remus"], []), parse("stuff; r?romulus, remus"))
        self.assertParsed((["romulus", "remus"], []), parse("stuff; r?romulus,remus"))
        self.assertParsed((["romulus"], []), parse("stuff; (r?romulus)"))
        self.assertParsed((["romulus", "remus"], []), parse("stuff; (r?romulus,remus)"))
        self.assertParsed((["romulus"], []), parse("stuff; [r?romulus]"))
        self.assertParsed(
            (["remus", "romulus"], []), parse(" stuff; [r?remus, r?romulus]")
        )
        self.assertParsed((["romulus"], []), parse("stuff; r?romulus, a=test-only"))
        self.assertParsed((["romulus"], []), parse("stuff; r?romulus, ux-r=test-only"))

        # now with r= mozphab granted syntax
        self.assertParsed(([], ["romulus"]), parse("stuff; r=romulus"))
        self.assertParsed(([], ["#romulus"]), parse("stuff; r=#romulus"))
        self.assertParsed(([], ["rom"]), parse("stuff; r=rom#ulus"))
        self.assertParsed(
            ([], ["romulus", "remus"]), parse("stuff; r=romulus, r=remus")
        )
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff; r=romulus,r=remus"))
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff; r=romulus, remus"))
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff; r=romulus,remus"))
        self.assertParsed(([], ["romulus"]), parse("stuff; (r=romulus)"))
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff; (r=romulus,remus)"))
        self.assertParsed(([], ["romulus"]), parse("stuff; [r=romulus]"))
        self.assertParsed(
            ([], ["remus", "romulus"]), parse("stuff; [r=remus, r=romulus]")
        )
        self.assertParsed(([], ["romulus"]), parse("stuff; r=romulus, a=test-only"))
        self.assertParsed(([], ["romulus"]), parse("stuff; r=romulus, a?test-only"))
        self.assertParsed(([], ["romulus"]), parse("stuff; r=romulus, ux-r=test-only"))

        # mixed r? and r=
        self.assertParsed((["romulus"], ["remus"]), parse("stuff; r?romulus r=remus"))
        self.assertParsed((["remus"], ["romulus"]), parse("stuff; r=romulus r?remus"))
        self.assertParsed(
            (["romulus", "gps"], ["remus"]), parse("stuff; r?romulus,gps r=remus")
        )
        self.assertParsed(
            (["romulus"], ["remus", "gps"]), parse("stuff; r?romulus r=remus,gps")
        )
        self.assertParsed(
            (["romulus", "next"], ["remus", "gps"]),
            parse("stuff; r?romulus r=remus r?next r=gps"),
        )
        self.assertParsed(
            (["romulus", "romulus!", "romulus"], ["romulus", "romulus!", "romulus"]),
            parse("stuff; r?romulus r=romulus r?romulus! r=romulus!,romulus r?romulus"),
        )
        self.assertParsed(
            (["remus", "gps"], ["romulus"]), parse("stuff; r=romulus r?remus,gps")
        )
        self.assertParsed(
            (["remus"], ["romulus", "gps"]), parse("stuff; r=romulus,gps r?remus")
        )

        # try some other separators than ;
        self.assertParsed(([], ["romulus"]), parse("stuff r=romulus"))
        self.assertParsed(
            ([], ["romulus", "remus"]), parse("stuff. r=romulus, r=remus")
        )
        self.assertParsed(
            ([], ["romulus", "remus"]), parse("stuff - r=romulus,r=remus")
        )
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff, r=romulus, remus"))
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff.. r=romulus,remus"))
        self.assertParsed(([], ["romulus"]), parse("stuff | (r=romulus)"))

        # make sure things work with different spacing
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff;r=romulus,r=remus"))
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff.r=romulus, r=remus"))
        self.assertParsed(([], ["romulus", "remus"]), parse("stuff,r=romulus, remus"))
        self.assertParsed(([], ["gps"]), parse("stuff; r=gps DONTBUILD (NPOTB)"))
        self.assertParsed(([], ["gps"]), parse("stuff; r=gps DONTBUILD"))
        self.assertParsed(([], ["gps"]), parse("stuff; r=gps (DONTBUILD)"))

        # make sure things work with a period in the nickname
        self.assertParsed(
            ([], ["jimmy.james", "bill.mcneal"]),
            parse("stuff;r=jimmy.james,r=bill.mcneal"),
        )

        # make sure period at the end does not get included
        self.assertParsed(([], ["jimmy"]), parse("stuff;r=jimmy."))

        # check some funky names too
        self.assertParsed(([], ["a"]), parse("stuff;r=a"))
        self.assertParsed(([], ["aa"]), parse("stuff;r=aa"))
        self.assertParsed(([], [".a"]), parse("stuff;r=.a"))
        self.assertParsed(([], ["..a"]), parse("stuff;r=..a"))
        self.assertParsed(([], ["...a"]), parse("stuff;r=...a"))
        self.assertParsed(([], ["a...a"]), parse("stuff;r=a...a"))
        self.assertParsed(([], ["a.b"]), parse("stuff;r=a.b"))
        self.assertParsed(([], ["a.b.c"]), parse("stuff;r=a.b.c"))
        self.assertParsed(([], ["-.-.-"]), parse("stuff;r=-.-.-"))

        # altogether now with some spaces sprinkled here and there
        self.assertParsed(
            (
                [],
                [
                    "a",
                    "aa",
                    ".a",
                    "..a",
                    "...a",
                    "a...a",
                    "a.b",
                    "a.b.c",
                    "-.-.-",
                ],
            ),
            parse("stuff;r=a,aa,.a,..a,...a, a...a,a.b, a.b.c, -.-.-"),
        )

        # bare r?
        self.assertParsed(([], []), parse("stuff; r?"))
        self.assertParsed(([], []), parse("stuff, r="))

        # oddball real-world examples
        self.assertParsed(
            ([], ["roc", "ehsan"]),
            parse(
                "Bug 1094764 - Implement AudioContext.suspend and friends.  r=roc,ehsan"
            ),
        )
        self.assertParsed(
            ([], ["bsmedberg", "dbaron"]),
            parse(
                "Bug 380783 - nsStringAPI.h: no equivalent of IsVoid (tell if "
                "string is null), patch by Mook <mook.moz+mozbz@gmail.com>, "
                "r=bsmedberg/dbaron, sr=dbaron, a1.9=bz"
            ),
        )
        self.assertParsed(
            ([], ["hsinyi"]),
            parse(
                "Bug 1181382: move declaration into namespace to resolve conflict. "
                "r=hsinyi. try: -b d -p all -u none -t none"
            ),
        )
        self.assertParsed(
            ([], ["bsmedberg"]),
            parse(
                "Bug 1024110 - Change Aurora's default profile behavior to use "
                "channel-specific profiles. r=bsmedberg f=gavin,markh"
            ),
        )
        self.assertParsed(
            ([], ["gijs"]),
            parse(
                "Bug 1199050 - Round off the corners of browser-extension-panel's "
                "content. ui-r=maritz, r=gijs"
            ),
        )
        self.assertParsed(
            ([], ["billm"]),
            parse(
                "Bug 1197422 - Part 2: [webext] Implement the pageAction API. "
                "r=billm ui-r=bwinton"
            ),
        )

    def test_morph_blocking_reviewers(self):
        def morph(title):
            commits = [Commit(title=title)]
            submit.morph_blocking_reviewers(commits)
            return commits[0].title

        assert "stuff" == morph("stuff")
        assert "stuff; r=romulus!" == morph("stuff; r!romulus")
        assert "stuff; r=romulus!, r=remus!" == morph("stuff; r!romulus, r!remus")
        assert "stuff; r=romulus!,remus!" == morph("stuff; r!romulus,remus")
        assert "stuff; r=romulus!, r=remus" == morph("stuff; r!romulus, r=remus")
        assert "stuff; r=romulus!" == morph("stuff; r!romulus!")
        assert "stuff; r=romulus!" == morph("stuff; r=romulus!")
        assert "stuff; r=romulus!." == morph("stuff; r!romulus.")

        assert "stuff; r=a!,a.b!" == morph("stuff; r!a,a.b")
        assert "stuff; r=a!, r=a.b" == morph("stuff; r!a, r=a.b")
        assert "stuff; r=a.b!" == morph("stuff; r!a.b!")
        assert "stuff; r=a.b!" == morph("stuff; r=a.b!")
        assert "stuff; r=a.b!." == morph("stuff; r!a.b.")

    def test_arc_diff_rev(self):
        parse = helpers.parse_arc_diff_rev

        assert 1 == parse("Differential Revision: https://example.com/D1")
        assert 22 == parse("Differential Revision: https://example.com/D22")
        assert 1 == parse("Differential Revision:https://example.com/D1")
        assert 1 == parse("Differential Revision:   https://example.com/D1")
        assert 22 == parse("   Differential Revision: https://example.com/D22")
        assert 1 == parse("Differential Revision: https://example.com/D1  ")
        assert 1 == parse("\n  Differential Revision: https://example.com/D1")
        assert 1 == parse("Differential Revision: https://example.com/D1\n")
        assert parse("Differential Revision: https://example.com/D1 1") is None
        assert 1 == parse("Differential Revision: http://example.com/D1")
        assert parse("\n  Differential Revision: http://example.com/Q1") is None

    def test_arc_reject(self):
        reject = helpers.has_arc_rejections

        assert reject("Summary: blah\nReviewers: blah\n")
        assert reject("Reviewers: blah\nSummary: blah\n")
        assert reject("blah\nSummary: blah\n\nReviewers: blah")
        assert reject("Summary:\n\nReviewers:\n\n")
        assert not reject("Summary: blah")
        assert not reject("Reviewers: blah")

    def test_commit_title_is_wip(self):
        assert not Commit(title="blah").wip_in_commit_title()
        assert Commit(title="WIP: blah").wip_in_commit_title()
        assert Commit(title="WIP blah").wip_in_commit_title()
        assert Commit(title="WIP").wip_in_commit_title()
        assert Commit(title="wip: blah").wip_in_commit_title()
        assert Commit(title="wip blah").wip_in_commit_title()
        assert Commit(title="wip").wip_in_commit_title()
        assert not Commit(title="WIPblah").wip_in_commit_title()
        assert not Commit(title=" WIP: blah").wip_in_commit_title()
        assert not Commit(title=" WIP blah").wip_in_commit_title()
        assert not Commit(title=" WIP").wip_in_commit_title()


if __name__ == "__main__":
    unittest.main()
