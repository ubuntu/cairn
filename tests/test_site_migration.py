"""The "Stuck in Proposed" board, and how it joins the merges board."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from cairn.build.site import (
    PLUS_ONE,
    SETTLING_DAYS,
    History,
    autopkgtest_url,
    blocking_rows,
    build,
    group_by_package_set,
    group_by_team,
    group_by_uploader,
    merge_rows,
    migration_overview,
    render_migration,
    retry_url,
    stuck_rows,
    uploads_seen,
)
from cairn.core.health import SourceHealth
from cairn.core.log import Event, EventType, replay
from cairn.ingest.base import Kind, Signal
from cairn.ingest.metadata import PackageMetadata, PublishedVersion, Snapshot

NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)
T0 = NOW - timedelta(days=30)


def stuck(name="libssh2", *, days=11, **payload):
    base = {
        "old_version": "1.0-1",
        "new_version": "1.0-2",
        "component": "main",
        "reasons": ["regression"],
        "britney_reasons": ["autopkgtest"],
        "tests": [
            {"test": "curl", "version": "8.0-1", "results": {"s390x": "regression"}}
        ],
        "missing_builds": [],
        "waits_for": [],
        "bugs": [],
        "hints": [],
        "in_proposed_since": (NOW - timedelta(days=days)).date().isoformat(),
    }
    return Signal(
        kind=Kind.MIGRATION_BLOCKED,
        source_package=name,
        series="stonking",
        payload=base | payload,
        # An older event's URL; the board must not depend on it.
        url=f"https://ubuntu-archive-team.ubuntu.com/proposed-migration/update_excuses.html#{name}",
    )


def merge(name, *, version="1.0-2", in_proposed=True):
    payload = {
        "ubuntu_version": version,
        "debian_version": "2.0-1",
        "base_version": "1.0",
        "component": "main",
        "new_upstream": True,
    }
    if in_proposed:
        payload["in_proposed"] = True
    return Signal(
        kind=Kind.NEEDS_MERGE, source_package=name, series="stonking", payload=payload
    )


def opened(sig, ts=T0):
    source = "migration" if sig.kind is Kind.MIGRATION_BLOCKED else "merges"
    return Event.of(EventType.OPENED, sig, source=source, ts=ts)


def updated(sig, ts):
    return Event.of(EventType.UPDATED, sig, source="migration", ts=ts)


def pub(version, *, uploader="kat", signer="kat", pocket="Proposed"):
    return PublishedVersion(
        version=version, pocket=pocket, uploader=uploader, signer=signer, published=None
    )


def meta(**packages):
    return Snapshot(collected_at=NOW, packages=packages)


def healthy():
    return {
        s: SourceHealth(s, last_attempt=NOW, last_success=NOW)
        for s in ("merges", "migration")
    }


class TestStuckRows:
    def test_reads_the_signal(self):
        [row] = stuck_rows(replay([opened(stuck())]), now=NOW)
        assert row.package == "libssh2"
        assert row.new_version == "1.0-2"
        assert row.days(NOW) == 11
        assert row.failing_tests[0].test == "curl"

    def test_longest_held_first_unknown_last(self):
        state = replay(
            [
                opened(stuck("young", days=4)),
                opened(stuck("old", days=40)),
                opened(stuck("undated", in_proposed_since=None)),
            ]
        )
        assert [r.package for r in stuck_rows(state, now=NOW)] == [
            "old",
            "young",
            "undated",
        ]

    def test_reasons_lead_with_what_a_person_can_act_on(self):
        sig = stuck(reasons=["tests_running", "needs_approval", "regression"])
        [row] = stuck_rows(replay([opened(sig)]), now=NOW)
        assert row.reasons == ("regression", "needs_approval", "tests_running")

    def test_names_the_uploader_of_the_stuck_version(self):
        """Not whoever uploaded last: that may be a newer, different upload."""
        owner = PackageMetadata(
            uploader="newer",
            publications=(pub("1.0-1", uploader="old", pocket="Release"), pub("1.0-2")),
        )
        [row] = stuck_rows(replay([opened(stuck())]), meta(libssh2=owner), now=NOW)
        assert row.uploader == "kat"
        assert not row.synced

    def test_an_unsigned_upload_is_a_sync(self):
        owner = PackageMetadata(
            publications=(pub("1.0-2", uploader="sanvila", signer=None),)
        )
        [row] = stuck_rows(replay([opened(stuck())]), meta(libssh2=owner), now=NOW)
        assert row.synced
        assert row.owner == PLUS_ONE

    def test_falls_back_to_the_latest_uploader_on_an_old_snapshot(self):
        [row] = stuck_rows(
            replay([opened(stuck())]),
            meta(libssh2=PackageMetadata(uploader="kat")),
            now=NOW,
        )
        assert row.uploader == "kat"
        assert not row.synced


class TestTestsFromTheDetail:
    """The log names failing tests; the detail says where and how."""

    def logged(self):
        """A payload as written since the split: names only."""
        sig = stuck(failing_tests=["curl"])
        payload = {k: v for k, v in sig.payload.items() if k != "tests"}
        return replay(
            [
                opened(
                    Signal(
                        kind=sig.kind,
                        source_package=sig.source_package,
                        series=sig.series,
                        payload=payload,
                    )
                )
            ]
        )

    def detail(self, version="1.0-2"):
        return {
            "packages": {
                "libssh2": {
                    "new_version": version,
                    "tests": [
                        {
                            "test": "curl",
                            "version": "8.0-1",
                            "results": {"s390x": "regression", "amd64": "running"},
                            "logs": {"s390x": "run1"},
                        }
                    ],
                }
            }
        }

    def test_results_come_from_the_detail(self):
        [row] = stuck_rows(self.logged(), now=NOW, detail=self.detail())
        [failing] = row.failing_tests
        assert [(r.arch, r.run) for r in failing.results] == [("s390x", "run1")]
        assert [r.arch for r in row.running_tests[0].results] == ["amd64"]

    def test_detail_for_another_upload_is_not_used(self):
        """It would show one upload's tests under another."""
        [row] = stuck_rows(self.logged(), now=NOW, detail=self.detail("1.0-3"))
        [failing] = row.failing_tests
        assert failing.test == "curl"
        assert failing.results == ()
        assert failing.by_status() == [("regression", ())]
        assert row.running_tests == ()

    def test_without_detail_the_log_still_names_the_test(self):
        [row] = stuck_rows(self.logged(), now=NOW)
        assert [t.test for t in row.failing_tests] == ["curl"]

    def test_blocking_rows_reach_the_test_owner_without_detail(self):
        [blocking] = blocking_rows(stuck_rows(self.logged(), now=NOW))
        assert blocking.test == "curl"

    def test_a_blocking_row_without_detail_still_says_regression(self):
        """Review on #28: the holding-back tables showed a blank status."""
        [blocking] = blocking_rows(stuck_rows(self.logged(), now=NOW))
        assert blocking.by_status() == [("regression", ())]

    def test_a_stale_detail_does_not_hide_a_new_failure(self):
        """Review on #28: the log says curl and wget fail; a detail left by
        a run that failed to save its own knows only curl."""
        sig = stuck(failing_tests=["curl", "wget"])
        payload = {k: v for k, v in sig.payload.items() if k != "tests"}
        state = replay(
            [
                opened(
                    Signal(
                        kind=sig.kind,
                        source_package=sig.source_package,
                        series=sig.series,
                        payload=payload,
                    )
                )
            ]
        )
        [row] = stuck_rows(state, now=NOW, detail=self.detail())
        assert [t.test for t in row.failing_tests] == ["curl", "wget"]
        assert all(t.results == () for t in row.failing_tests)

    def test_a_stale_detail_does_not_bring_back_a_cleared_failure(self):
        sig = stuck(failing_tests=[], reasons=["tests_running"])
        payload = {k: v for k, v in sig.payload.items() if k != "tests"}
        state = replay(
            [
                opened(
                    Signal(
                        kind=sig.kind,
                        source_package=sig.source_package,
                        series=sig.series,
                        payload=payload,
                    )
                )
            ]
        )
        [row] = stuck_rows(state, now=NOW, detail=self.detail())
        assert row.failing_tests == ()

    def test_an_old_format_log_line_takes_the_detail(self):
        """Nothing in a payload written before the split to disagree with."""
        [row] = stuck_rows(replay([opened(stuck())]), now=NOW, detail=self.detail())
        assert [r.arch for r in row.running_tests[0].results] == ["amd64"]

    def test_the_holding_page_names_the_status_without_detail(self, tmp_path):
        owners = meta(curl=PackageMetadata(teams=("t",)))
        build(
            self.logged(),
            healthy(),
            owners,
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        blocking = (tmp_path / "holding/teams/t.html").read_text()
        blocking = blocking.split('id="blocking"')[1]
        assert ">Regression<" in blocking


class TestSettling:
    def test_a_young_upload_is_settling(self):
        [row] = stuck_rows(replay([opened(stuck(days=SETTLING_DAYS - 1))]), now=NOW)
        assert row.settling(NOW)

    def test_an_old_upload_is_not(self):
        [row] = stuck_rows(replay([opened(stuck(days=SETTLING_DAYS))]), now=NOW)
        assert not row.settling(NOW)

    def test_only_waiting_for_tests_is_not_settling_once_old(self):
        """Tests re-running on an upload stuck for weeks hide nothing."""
        sig = stuck(days=40, reasons=["tests_running"], tests=[])
        [row] = stuck_rows(replay([opened(sig)]), now=NOW)
        assert not row.settling(NOW)


class TestHistory:
    def test_counts_distinct_uploads_under_one_signal(self):
        first = stuck(new_version="1.0-2")
        second = stuck(new_version="1.0-3")
        events = [opened(first), updated(second, T0 + timedelta(days=5))]
        assert list(uploads_seen(events).values()) == [2]
        [row] = stuck_rows(replay(events), now=NOW, uploads=uploads_seen(events))
        assert row.uploads == 2

    def test_a_reason_change_is_not_a_new_upload(self):
        events = [
            opened(stuck()),
            updated(
                stuck(reasons=["regression", "needs_approval"]), T0 + timedelta(days=1)
            ),
        ]
        assert list(uploads_seen(events).values()) == [1]


class TestBlockingInversion:
    def test_the_tests_owner_sees_the_upload_they_hold_back(self):
        state = replay([opened(stuck())])
        rows = stuck_rows(state, now=NOW)
        owners = meta(curl=PackageMetadata(teams=("foundations-bugs",)))
        [blocking] = blocking_rows(rows, owners)
        assert blocking.test == "curl"
        assert blocking.holding.package == "libssh2"
        assert blocking.teams == ("foundations-bugs",)

    def test_a_package_failing_its_own_tests_is_not_repeated(self):
        sig = stuck(
            tests=[
                {
                    "test": "libssh2",
                    "version": "1.0-2",
                    "results": {"amd64": "regression"},
                }
            ]
        )
        rows = stuck_rows(replay([opened(sig)]), now=NOW)
        assert blocking_rows(rows) == []


class TestOwnerGroups:
    def state_and_meta(self):
        state = replay([opened(stuck()), opened(merge("libssh2"))])
        owners = meta(
            libssh2=PackageMetadata(
                teams=("ubuntu-server",),
                package_sets=("core",),
                publications=(pub("1.0-2"),),
            ),
            curl=PackageMetadata(teams=("foundations-bugs",), package_sets=("core",)),
        )
        return state, owners

    def test_one_page_carries_merges_and_stuck_uploads(self):
        state, owners = self.state_and_meta()
        merges = merge_rows(state, owners, now=NOW)
        rows = stuck_rows(state, owners, now=NOW)
        [team] = [g for g in group_by_team(merges, rows) if g.name == "ubuntu-server"]
        assert team.count == 1
        assert team.stuck_count == 1

    def test_regressing_tests_reach_the_tests_team(self):
        state, owners = self.state_and_meta()
        rows = stuck_rows(state, owners, now=NOW)
        groups = {
            g.name: g for g in group_by_team([], rows, blocking_rows(rows, owners))
        }
        assert groups["foundations-bugs"].blocking_count == 1
        assert groups["foundations-bugs"].stuck_count == 0

    def test_package_sets_get_both(self):
        state, owners = self.state_and_meta()
        rows = stuck_rows(state, owners, now=NOW)
        [core] = group_by_package_set([], rows, blocking_rows(rows, owners))
        assert (core.stuck_count, core.blocking_count) == (1, 1)

    def test_regressing_tests_are_not_routed_by_uploader(self):
        state, owners = self.state_and_meta()
        rows = stuck_rows(state, owners, now=NOW)
        groups = group_by_uploader([], rows, blocking_rows(rows, owners))
        assert all(g.blocking_count == 0 for g in groups)

    def test_syncs_go_to_plus_one_maintenance(self):
        owner = PackageMetadata(
            publications=(pub("1.0-2", uploader="sanvila", signer=None),)
        )
        rows = stuck_rows(replay([opened(stuck())]), meta(libssh2=owner), now=NOW)
        [group] = group_by_uploader([], rows)
        assert group.name == PLUS_ONE
        assert group.title == "+1 maintenance"
        assert "sanvila" not in {g.name for g in group_by_uploader([], rows)}

    def test_plus_one_comes_after_people(self):
        sync = PackageMetadata(publications=(pub("1.0-2", uploader="x", signer=None),))
        state = replay([opened(stuck("a")), opened(stuck("b")), opened(stuck("c"))])
        owners = meta(
            a=sync,
            b=sync,
            c=PackageMetadata(publications=(pub("1.0-2", uploader="kat"),)),
        )
        groups = group_by_uploader([], stuck_rows(state, owners, now=NOW))
        assert [g.name for g in groups] == ["kat", PLUS_ONE]


class TestPages:
    def built(self, tmp_path, events, owners):
        build(
            replay(events),
            healthy(),
            owners,
            out=tmp_path,
            now=NOW,
            series="stonking",
            history=History.of(events),
        )
        return tmp_path

    def owners(self):
        return meta(
            libssh2=PackageMetadata(
                teams=("ubuntu-server",), publications=(pub("1.0-2"),)
            ),
            curl=PackageMetadata(teams=("foundations-bugs",)),
        )

    def test_writes_the_migration_index(self, tmp_path):
        out = self.built(tmp_path, [opened(stuck())], self.owners())
        page = (out / "migration/index.html").read_text()
        assert "Stuck in Proposed" in page
        assert "migration/teams/ubuntu-server.html" in page
        assert 'aria-current="page"' in page

    def test_the_index_explains_reasons_as_text_with_a_guide(self):
        html = render_migration(
            replay([opened(stuck())]), healthy(), self.owners(), now=NOW
        )
        why = html.split('id="why_stuck"')[1].split("</ul>")[0]
        assert "Test regression" in why
        assert "autopkgtest-regressions" in why
        assert ">regression<" not in why  # the code never reaches the page
        assert 'href="?reason=regression#the_list"' in why

    def test_the_series_carries_launchpads_status_not_a_freeze_banner(self):
        """Launchpad is the system of record for the series; a banner that
        inferred a freeze from britney's hints is gone."""
        frozen = stuck(reasons=["needs_approval"], hints=["freeze"])
        state = replay([opened(frozen)])
        html = render_migration(
            state,
            healthy(),
            now=NOW,
            series="stonking",
            series_status="Pre-release Freeze",
        )
        assert "stonking (pre-release freeze)" in html
        assert "is frozen" not in html
        # The reason itself is still explained, with its guide.
        assert "freeze-exceptions" in html
        quiet = render_migration(state, healthy(), now=NOW, series="stonking")
        assert "stonking (" not in quiet

    def test_owner_page_explains_why_with_working_links(self, tmp_path):
        sig = stuck(
            reasons=["regression", "missing_build"],
            missing_builds=["riscv64"],
            bugs=[2167365],
        )
        out = self.built(tmp_path, [opened(sig)], self.owners())
        page = (out / "migration/teams/ubuntu-server.html").read_text()
        row = page.split('id="libssh2"')[1].split("</tr>")[0]
        assert "Test regression" in row
        assert "https://autopkgtest.ubuntu.com/packages/c/curl/stonking/s390x" in row
        assert "/+source/libssh2/1.0-2/+latestbuild/riscv64" in row
        assert "https://bugs.launchpad.net/bugs/2167365" in row
        # The package opens Launchpad, never britney's page, even though this
        # event stored the old britney URL.
        assert 'href="https://launchpad.net/ubuntu/+source/libssh2"' in row
        assert "update_excuses" not in row

    def test_the_tests_team_page_says_what_it_holds_back(self, tmp_path):
        """On its own tab: below a long stuck table nobody scrolled to it."""
        out = self.built(tmp_path, [opened(stuck())], self.owners())
        page = (out / "holding/teams/foundations-bugs.html").read_text()
        blocking = page.split('id="blocking"')[1]
        assert "curl" in blocking
        assert "libssh2" in blocking

    def test_young_uploads_share_the_list_marked_settling(self, tmp_path):
        """One list (Nov 2026): settling uploads were a tab of their own,
        which split one question over two lists."""
        events = [opened(stuck("old", days=20)), opened(stuck("new", days=1))]
        owners = meta(
            old=PackageMetadata(teams=("t",)), new=PackageMetadata(teams=("t",))
        )
        page = (
            self.built(tmp_path, events, owners) / "migration/teams/t.html"
        ).read_text()
        assert 'id="still_settling"' not in page
        assert page.index('id="old"') < page.index('id="new"')
        new = page.split('id="new"')[1].split("</tr>")[0]
        old = page.split('id="old"')[1].split("</tr>")[0]
        assert ">still settling<" in new and ">still settling<" not in old
        assert "settling" in new.split('data-f-history="')[1].split('"')[0]
        assert "settled" in old.split('data-f-history="')[1].split('"')[0]
        # The count filters the list rather than opening a tab.
        assert 'href="?history=settling#stuck">1 still settling</a>' in page

    def test_the_board_has_one_list_and_statistics(self, tmp_path):
        events = [
            opened(stuck("old", days=20)),
            opened(stuck("older", days=30)),
            opened(stuck("new", days=1)),
        ]
        board = (
            self.built(tmp_path, events, meta()) / "migration/index.html"
        ).read_text()
        tabs = board.split('aria-label="Proposed queue"')[1].split("</nav>")[0]
        assert re.findall(r'data-tab="(\w+)"', tabs) == ["stuck_list", "board_stats"]
        assert '<span>Stuck (<span data-tab-count="stuck_list">3</span>)' in tabs
        assert 'class="cairn-tab-panel" id="stuck_list" data-filter-group' in board
        assert '<option value="settling">Still settling</option>' in board

    def test_the_page_is_called_proposed_queue(self, tmp_path):
        board = (
            self.built(tmp_path, [opened(stuck())], meta()) / "migration/index.html"
        ).read_text()
        assert "<title>Cairn | Proposed Queue</title>" in board
        assert '<h1 class="p-heading--2">Proposed Queue</h1>' in board

    def test_reuploads_are_counted(self, tmp_path):
        events = [
            opened(stuck(new_version="1.0-2")),
            updated(stuck(new_version="1.0-3"), T0 + timedelta(days=3)),
        ]
        page = (
            self.built(tmp_path, events, self.owners())
            / "migration/teams/ubuntu-server.html"
        ).read_text()
        assert "2 uploads" in page

    def test_javascript_is_one_external_enhancement(self, tmp_path):
        """Sorting and filtering came from user feedback; the pages stay
        complete without them. One shared file, no inline code, and filter
        controls hidden until the script can make them work."""
        out = self.built(
            tmp_path, [opened(stuck()), opened(merge("libssh2"))], self.owners()
        )
        assert (out / "assets/cairn.js").exists()
        for page in out.rglob("*.html"):
            html = page.read_text()
            scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, flags=re.S)
            assert len(scripts) == 1, page
            assert scripts[0].strip() == "", page
            assert re.search(r'assets/cairn\.js\?v=\w+" defer', html), page
            for form in re.findall(r'<form class="cairn-filters"[^>]*>', html):
                assert "hidden" in form, page


class TestSeparatePages:
    """Merges and stuck uploads are separate pages per owner: one page with
    both grew as long as britney's own excuses page."""

    def built(self, tmp_path, events, owners):
        build(
            replay(events), healthy(), owners, out=tmp_path, now=NOW, series="stonking"
        )
        return tmp_path

    def owners(self):
        return meta(
            libssh2=PackageMetadata(
                teams=("ubuntu-server",), publications=(pub("1.0-2"),)
            )
        )

    def test_each_kind_has_its_own_page(self, tmp_path):
        out = self.built(
            tmp_path, [opened(stuck()), opened(merge("libssh2"))], self.owners()
        )
        merges = (out / "merges/teams/ubuntu-server.html").read_text()
        stuck_page = (out / "migration/teams/ubuntu-server.html").read_text()
        # One row per page, and each is that board's own kind of row.
        assert merges.count('id="libssh2"') == 1
        assert stuck_page.count('id="libssh2"') == 1
        assert 'data-heading="Debian"' in merges.split('id="libssh2"')[1]
        assert "p-table--mobile-card cairn-stuck" not in merges
        assert 'data-heading="Why it is held"' in stuck_page.split('id="libssh2"')[1]
        assert 'data-heading="Debian"' not in stuck_page

    def test_no_empty_page_for_an_owner_with_one_kind(self, tmp_path):
        out = self.built(tmp_path, [opened(stuck())], self.owners())
        assert (out / "migration/teams/ubuntu-server.html").exists()
        assert not (out / "merges/teams/ubuntu-server.html").exists()

    def test_each_page_counts_only_its_own_board(self, tmp_path):
        """No header link to the owner's other page: the rows link to each
        other's row for the same package, and the navigation switches boards."""
        out = self.built(
            tmp_path, [opened(stuck()), opened(merge("libssh2"))], self.owners()
        )
        merges = (out / "merges/teams/ubuntu-server.html").read_text()
        stuck_page = (out / "migration/teams/ubuntu-server.html").read_text()
        merges_header = merges.split("<h1")[1].split("</section>")[0]
        stuck_header = stuck_page.split("<h1")[1].split("</section>")[0]
        assert "stuck in proposed" not in merges_header
        assert "merge candidate" not in stuck_header
        assert 'href="../../migration/teams/ubuntu-server.html' in merges  # row chip

    def test_titles_name_the_kind(self, tmp_path):
        out = self.built(
            tmp_path, [opened(stuck()), opened(merge("libssh2"))], self.owners()
        )
        assert (
            "<title>Cairn | Merges for ubuntu-server</title>"
            in (out / "merges/teams/ubuntu-server.html").read_text()
        )
        assert (
            "<title>Cairn | Proposed Queue for ubuntu-server</title>"
            in (out / "migration/teams/ubuntu-server.html").read_text()
        )

    def test_the_stuck_page_selects_its_nav_item(self, tmp_path):
        out = self.built(tmp_path, [opened(stuck())], self.owners())
        page = (out / "migration/teams/ubuntu-server.html").read_text()
        nav = page.split('aria-label="Main"')[1].split("</nav>")[0]
        selected = nav.split("is-selected")[1].split("</ul>")[0]
        assert ">Stuck in Proposed</a>" in selected
        # An owner page is in the section, but it is neither menu page.
        assert "aria-current" not in nav


def chip(html, text):
    """The <a class="p-chip..."> element whose value is `text`."""
    for part in html.split("<a ")[1:]:
        tag = part.partition("</a>")[0]
        if "p-chip" in tag and f">{text}<" in tag:
            return tag
    raise AssertionError(f"no chip {text!r}")


class TestCrossLinkChips:
    """The two boards point at each other with chips that are real links."""

    def build(self, tmp_path, events, owners):
        build(
            replay(events), healthy(), owners, out=tmp_path, now=NOW, series="stonking"
        )

    def owners(self):
        return meta(
            libssh2=PackageMetadata(
                teams=("ubuntu-server",), publications=(pub("1.0-2"),)
            )
        )

    def test_a_blocked_proposed_merge_links_to_its_stuck_row(self, tmp_path):
        self.build(tmp_path, [opened(stuck()), opened(merge("libssh2"))], self.owners())
        page = (tmp_path / "merges/teams/ubuntu-server.html").read_text()
        row = page.split('id="libssh2"')[1].split("</tr>")[0]
        tag = chip(row, "stuck in proposed")
        assert 'class="p-chip' in tag
        assert 'href="../../migration/teams/ubuntu-server.html#libssh2"' in tag
        assert "&rarr;" in tag or "\u2192" in tag

    def test_the_link_falls_back_to_the_uploaders_page(self, tmp_path):
        """The merge's team does not own the stuck upload: link where it is."""
        owners = meta(
            libssh2=PackageMetadata(
                teams=("ubuntu-server",), publications=(pub("1.0-2"),)
            )
        )
        events = [opened(stuck()), opened(merge("libssh2"))]
        self.build(tmp_path, events, owners)
        page = (tmp_path / "merges/uploaders/kat.html").read_text()
        tag = chip(page.split('id="libssh2"')[1], "stuck in proposed")
        assert 'href="../../migration/uploaders/kat.html#libssh2"' in tag
        target = (tmp_path / "migration/uploaders/kat.html").read_text()
        assert 'id="libssh2"' in target

    def test_an_unblocked_proposed_merge_is_a_plain_tag(self, tmp_path):
        """The version beside it already links to the upload on Launchpad,
        so a second identical link would add nothing."""
        self.build(tmp_path, [opened(merge("libssh2"))], self.owners())
        page = (tmp_path / "merges/teams/ubuntu-server.html").read_text()
        row = page.split('id="libssh2"')[1].split("</tr>")[0]
        cell = row.split('data-heading="Ubuntu"')[1].split("</td>")[0]
        assert '<span class="p-chip__value">proposed</span>' in cell
        assert cell.count("<a ") == 1
        assert cell.count("+source/libssh2/1.0-2") == 1
        assert ">stuck in proposed<" not in row

    def test_a_stuck_upload_that_still_needs_a_merge_links_to_it(self, tmp_path):
        """shadow: the stuck upload is a delta, and Debian is still ahead."""
        events = [
            opened(stuck(new_version="1.0-1ubuntu2")),
            opened(merge("libssh2", in_proposed=False, version="1.0-1ubuntu1")),
        ]
        self.build(tmp_path, events, self.owners())
        page = (tmp_path / "migration/teams/ubuntu-server.html").read_text()
        row = page.split('id="libssh2"')[1].split("</tr>")[0]
        tag = chip(row, "needs merge")
        assert 'href="../../merges/teams/ubuntu-server.html#libssh2"' in tag

    def test_link_chips_are_neutral_not_coloured(self, tmp_path):
        """A linked chip reads as a tag: no coloured variant, on either board."""
        events = [
            opened(stuck(new_version="1.0-2ubuntu1")),
            opened(merge("libssh2", version="1.0-2ubuntu1")),
        ]
        self.build(tmp_path, events, self.owners())
        for path, text in (
            ("migration/teams/ubuntu-server.html", "needs merge"),
            ("merges/teams/ubuntu-server.html", "stuck in proposed"),
        ):
            tag = chip((tmp_path / path).read_text(), text)
            assert tag.startswith('class="p-chip is-inline'), tag


class TestMergeRowsNameTheirOwnVersionsUploader:
    def test_the_proposed_version_names_its_uploader(self):
        """Issue #10's follow-up: the row must not borrow another version's uploader."""
        owner = PackageMetadata(
            uploader="whoever-is-newest",
            publications=(
                pub("1.0-1", uploader="nadzeya", pocket="Release"),
                pub("1.0-2", uploader="mwhudson"),
            ),
        )
        rows = merge_rows(
            replay([opened(merge("shadow", version="1.0-2"))]),
            meta(shadow=owner),
            now=NOW,
        )
        assert rows[0].uploader == "mwhudson"
        rows = merge_rows(
            replay([opened(merge("shadow", version="1.0-1", in_proposed=False))]),
            meta(shadow=owner),
            now=NOW,
        )
        assert rows[0].uploader == "nadzeya"


def test_autopkgtest_urls_follow_the_pool_layout():
    assert autopkgtest_url("curl") == "https://autopkgtest.ubuntu.com/packages/c/curl"
    assert autopkgtest_url("libssh2", "stonking", "s390x") == (
        "https://autopkgtest.ubuntu.com/packages/libs/libssh2/stonking/s390x"
    )


class TestSnapshotFile:
    def test_publications_survive_a_round_trip(self, tmp_path):
        from cairn.ingest import metadata

        path = tmp_path / "packages.json"
        owner = PackageMetadata(
            uploader="kat",
            publications=(pub("1.0-2", signer=None), pub("1.0-1", pocket="Release")),
        )
        metadata.save(path, meta(libssh2=owner))
        loaded = metadata.load(path).get("libssh2")
        assert loaded == owner
        assert loaded.publication("1.0-2").synced

    def test_a_snapshot_from_before_publications_still_loads(self, tmp_path):
        import json

        from cairn.ingest import metadata

        path = tmp_path / "packages.json"
        path.write_text(
            json.dumps(
                {
                    "collected_at": NOW.isoformat(),
                    "packages": {"cron": {"uploader": "doko", "teams": []}},
                }
            )
        )
        cron = metadata.load(path).get("cron")
        assert cron.uploader == "doko"
        assert cron.publications == ()
        assert cron.publication("1.0") is None


class TestYoungHistory:
    """cairn cannot know what happened before it started looking."""

    def test_a_new_log_does_not_claim_the_whole_board_is_new(self):
        html = render_migration(replay([opened(stuck(), ts=NOW)]), healthy(), now=NOW)
        assert "stuck this week" not in html
        assert "started tracking" not in html

    def test_a_week_of_history_shows_weekly_movement(self):
        html = render_migration(
            replay([opened(stuck(), ts=NOW - timedelta(days=8))]), healthy(), now=NOW
        )
        assert "stuck this week" in html
        assert "started tracking" not in html


def test_guide_links_name_their_target():
    html = render_migration(replay([opened(stuck())]), healthy(), now=NOW)
    why = html.split('id="why_stuck"')[1].split("</ul>")[0]
    # "guide" on screen; the link's full name says which guide.
    link = why.split(">guide<")[1].split("</a>")[0]
    assert "Autopkgtest regressions" in link
    # Marked as leaving the site before the click.
    assert "p-icon--external-link" in link
    assert "Ubuntu project docs" not in why


def test_a_long_regression_list_shows_five_and_links_the_rest(tmp_path):
    """Only the package page lists every test: the same upload appears on
    the board, its owners' pages and the work queues (26 Nov 2026: the
    board was 28 MB of repeated test lines)."""
    many = [
        {"test": f"t{i}", "version": "1", "results": {"s390x": "regression"}}
        for i in range(10)
    ]
    sig = stuck(tests=many, reasons=["regression", "needs_approval"])
    owners = meta(libssh2=PackageMetadata(teams=("t",)))
    build(
        replay([opened(sig)]),
        healthy(),
        owners,
        out=tmp_path,
        now=NOW,
        series="stonking",
    )
    row = (tmp_path / "migration/teams/t.html").read_text().split('id="libssh2"')[1]
    row = row.split("</tr>")[0]
    assert ">t4<" in row and ">t5<" not in row and ">t9<" not in row
    assert "<details" not in row
    more = row.split('class="cairn-more"')[1].split("</p>")[0]
    assert 'href="../../packages/libssh2.html#why_held"' in more
    assert ">5 more failing tests<" in more
    assert "Needs approval" in row.split('class="cairn-more"')[1]

    page = (tmp_path / "packages/libssh2.html").read_text()
    shown, folded = page.split('id="why_held"')[1].split("<details", 1)
    assert ">t4<" in shown and ">t5<" not in shown
    assert "5 more failing tests" in folded and ">t9<" in folded


class TestUploaderIsTheChangelogPersonNotTheSponsor:
    """Measured: shadow 1:4.19.3-2ubuntu1, creator nadzeya, signer seb128."""

    def sponsored(self):
        return PackageMetadata(
            publications=(pub("1.0-2", uploader="nadzeya", signer="seb128"),)
        )

    def test_a_stuck_row_names_the_changelog_person(self):
        [row] = stuck_rows(
            replay([opened(stuck())]), meta(libssh2=self.sponsored()), now=NOW
        )
        assert row.uploader == "nadzeya"
        assert not row.synced

    def test_the_sponsor_gets_no_page(self, tmp_path):
        build(
            replay([opened(stuck()), opened(merge("libssh2"))]),
            healthy(),
            meta(libssh2=self.sponsored()),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        assert (tmp_path / "migration/uploaders/nadzeya.html").exists()
        assert (tmp_path / "merges/uploaders/nadzeya.html").exists()
        assert not list(tmp_path.rglob("seb128.html"))
        everything = "".join(p.read_text() for p in tmp_path.rglob("*.html"))
        # Search boxes use seb128 as an example name; only data counts here.
        everything = re.sub(r'placeholder="[^"]*"', "", everything)
        assert "seb128" not in everything

    def test_launchpad_creator_is_read_as_the_uploader(self):
        import json

        from cairn.ingest import publications

        raw = json.dumps(
            {
                "entries": [
                    {
                        "source_package_name": "shadow",
                        "source_package_version": "1:4.19.3-2ubuntu1",
                        "package_creator_link": "https://api.launchpad.net/devel/~nadzeya",
                        "package_signer_link": "https://api.launchpad.net/devel/~seb128",
                    }
                ]
            }
        ).encode()
        [found], _ = publications.parse_page(raw)
        assert found.uploader == "nadzeya"
        assert found.signer == "seb128"


class TestRetryLinks:
    """The ♻ britney's excuses page puts beside every regression."""

    def page(self, tmp_path, path="migration/teams/t.html", **extra):
        owners = meta(
            libssh2=PackageMetadata(teams=("t",)), curl=PackageMetadata(teams=("t",))
        )
        build(
            replay([opened(stuck(**extra))]),
            healthy(),
            owners,
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        return (tmp_path / path).read_text()

    def test_matches_britneys_own_link(self):
        """Byte for byte: measured equal on all 724 regressions, 1 Oct 2026."""
        assert retry_url("curl", "s390x", "stonking", "libssh2", "1.11.1-6") == (
            "https://autopkgtest.ubuntu.com/request.cgi?release=stonking"
            "&arch=s390x&package=curl&trigger=libssh2%2F1.11.1-6"
        )

    def test_quotes_epochs_and_plus_like_britney(self):
        url = retry_url("x", "amd64", "stonking", "shadow", "1:4.19.3+dfsg-2")
        assert url.endswith("trigger=shadow%2F1%3A4.19.3%2Bdfsg-2")

    def test_every_regressed_arch_gets_one_on_the_stuck_row(self, tmp_path):
        sig = {
            "tests": [
                {
                    "test": "curl",
                    "version": "8",
                    "results": {"arm64": "regression", "s390x": "regression"},
                }
            ]
        }
        row = self.page(tmp_path, **sig).split('id="libssh2"')[1].split("</tr>")[0]
        for arch in ("arm64", "s390x"):
            assert f"arch={arch}&amp;package=curl&amp;trigger=libssh2%2F1.0-2" in row
        assert row.count('class="cairn-retry"') == 2
        assert '<span class="u-off-screen"> curl on s390x (opens in a new tab)' in row

    def test_says_rerun_in_words_with_a_decorative_icon(self, tmp_path):
        """Text carries the meaning; the icon is hidden from screen readers."""
        row = self.page(tmp_path).split('id="libssh2"')[1].split("</tr>")[0]
        link = row.split('class="cairn-retry"')[1].split("</a>")[0]
        assert 'class="cairn-retry__icon" aria-hidden="true"></span>rerun<' in link
        assert "<svg" not in link, "drawn once in cairn.css, not per link"
        assert "&#9851;" not in link and "♻" not in link

    def test_the_tests_owner_can_retry_too(self, tmp_path):
        page = self.page(tmp_path, path="holding/teams/t.html")
        blocking = page.split('id="blocking"')[1]
        assert "package=curl&amp;trigger=libssh2%2F1.0-2" in blocking

    def test_only_regressions_get_one(self, tmp_path):
        row = self.page(
            tmp_path,
            reasons=["missing_build"],
            tests=[],
            missing_builds=["riscv64"],
        )
        assert "request.cgi" not in row


class TestUploadColumn:
    def row(self, tmp_path, **extra):
        build(
            replay([opened(stuck(**extra))]),
            healthy(),
            meta(libssh2=PackageMetadata(teams=("t",))),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        page = (tmp_path / "migration/teams/t.html").read_text()
        return page.split('id="libssh2"')[1].split("</tr>")[0]

    def test_both_versions_link_to_launchpad(self, tmp_path):
        row = self.row(tmp_path, old_version="1:1.0-1")
        assert 'href="https://launchpad.net/ubuntu/+source/libssh2/1%3A1.0-1"' in row
        assert 'href="https://launchpad.net/ubuntu/+source/libssh2/1.0-2"' in row

    def test_a_new_package_has_nothing_to_link(self, tmp_path):
        row = self.row(tmp_path, old_version="-")
        upload = row.split('data-heading="Upload"')[1].split("</td>")[0]
        assert ">none<" in upload
        assert "+source/libssh2/-" not in row

    def test_shows_the_component(self, tmp_path):
        row = self.row(tmp_path, component="universe")
        assert 'data-heading="Component" class="cairn-component">' in row
        assert "universe" in row.split('data-heading="Component"')[1].split("</td>")[0]


class TestWhyColumn:
    def row(self, tmp_path, **extra):
        build(
            replay([opened(stuck(**extra))]),
            healthy(),
            meta(libssh2=PackageMetadata(teams=("t",))),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        page = (tmp_path / "migration/teams/t.html").read_text()
        return page.split('id="libssh2"')[1].split("</tr>")[0]

    @pytest.mark.parametrize(
        ("reason", "label", "says"),
        [
            (
                "breaks_installs",
                "Tried by britney, then skipped",
                "Britney tried to migrate it and backed out",
            ),
            (
                "will_attempt",
                "Ready, outcome not known",
                "Britney says it will attempt the migration",
            ),
        ],
    )
    def test_a_candidate_that_stayed_says_what_britney_did(
        self, tmp_path, reason, label, says
    ):
        """Not a bare label: it says what happened, and links to the tab
        that explains britney's run log."""
        row = self.row(tmp_path, reasons=[reason], tests=[])
        assert f"<strong>{label}</strong>" in row
        assert says in row
        assert (
            'href="../../migration/update-output.html#how_to_read">Learn more<' in row
        )
        page = (tmp_path / "migration/index.html").read_text()
        assert f'<option value="{reason}">{label}</option>' in page
        uo = (tmp_path / "migration/update-output.html").read_text()
        assert 'id="how_to_read"' in uo

    def test_one_line_per_failing_test(self, tmp_path):
        tests = [
            {"test": "curl", "version": "8", "results": {"s390x": "regression"}},
            {"test": "wget", "version": "1", "results": {"amd64": "regression"}},
        ]
        row = self.row(tmp_path, tests=tests)
        items = row.split('class="cairn-tests"')[1].split("</ul>")[0].split("<li>")[1:]
        assert len(items) == 2
        assert ">curl<" in items[0] and ">wget<" in items[1]

    def test_reasons_are_plain_text_not_coloured_badges(self, tmp_path):
        row = self.row(
            tmp_path,
            reasons=["regression", "needs_approval", "tests_running"],
            hints=["freeze"],
        )
        assert "<strong>Test regression</strong>" in row
        assert "<strong>Needs approval</strong>" in row
        assert "freeze block" in row
        assert "p-status-label" not in row

    def test_the_test_name_is_bold_and_only_architectures_link(self, tmp_path):
        """Package and architecture must not look alike."""
        tests = [
            {"test": "curl", "version": "8.0-1", "results": {"s390x": "regression"}}
        ]
        row = self.row(tmp_path, tests=tests)
        line = row.split('class="cairn-tests"')[1].split("</li>")[0]
        assert (
            '<strong>curl</strong><span class="cairn-test-version">/8.0-1</span>:'
            in line
        )
        # No link on the name: the test's history link comes after the results.
        assert "href" not in line.split("<strong>curl</strong>")[0]
        assert (
            'href="https://autopkgtest.ubuntu.com/packages/c/curl/stonking/s390x"'
            in line
        )

    def test_rerun_comes_before_the_regression_tag(self, tmp_path):
        tests = [{"test": "curl", "version": "8", "results": {"s390x": "regression"}}]
        line = self.row(tmp_path, tests=tests).split('class="cairn-tests"')[1]
        line = line.split("</li>")[0]
        assert (
            line.index(">s390x<")
            < line.index("cairn-retry")
            < line.index(">Regression<")
        )
        assert (
            'class="p-chip--negative is-readonly is-inline is-dense cairn-status'
            in line
        )

    def test_architectures_with_one_status_share_one_tag(self, tmp_path):
        tests = [
            {
                "test": "neutron",
                "version": "1",
                "results": dict.fromkeys(("amd64", "arm64", "ppc64el"), "running"),
            }
        ]
        row = self.row(tmp_path, tests=tests, reasons=["tests_running"])
        line = row.split('class="cairn-tests"')[1].split("</li>")[0]
        assert line.count(">Test in progress<") == 1
        assert "p-chip--information" in line
        # Still running: no log and nothing to rerun, so the architectures
        # are text, and the test's history is the one link.
        assert "amd64, arm64, ppc64el" in line
        assert "stonking/amd64" not in line
        assert ">history<" in line
        assert "cairn-retry" not in line

    def test_mixed_failures_get_a_tag_each_regressions_first(self, tmp_path):
        tests = [
            {
                "test": "curl",
                "version": "8",
                "results": {"amd64": "reference_running", "s390x": "regression"},
            }
        ]
        line = self.row(tmp_path, tests=tests).split('class="cairn-tests"')[1]
        line = line.split("</li>")[0]
        assert line.index(">Regression<") < line.index(
            ">Regression, rechecking baseline<"
        )
        assert line.count('class="cairn-retry"') == 2

    def test_running_tests_are_listed_under_their_reason(self, tmp_path):
        tests = [
            {"test": "curl", "version": "8", "results": {"s390x": "regression"}},
            {"test": "wget", "version": "1", "results": {"arm64": "running"}},
        ]
        row = self.row(tmp_path, tests=tests, reasons=["regression", "tests_running"])
        failing, running = row.split("Tests still running")
        assert ">curl<" in failing and ">wget<" not in failing
        assert ">wget<" in running and "Test in progress" in running
        # A running test has nothing to rerun yet.
        assert "cairn-retry" not in running

    def test_missing_builds_link_to_launchpad_per_arch(self, tmp_path):
        row = self.row(
            tmp_path,
            reasons=["missing_build"],
            tests=[],
            missing_builds=["amd64", "riscv64"],
        )
        assert row.count("+latestbuild/") == 2
        assert "<strong>Missing build</strong>" in row

    def test_both_kinds_of_failure_can_be_rerun(self, tmp_path):
        """Britney offers the retry on both kinds of failure; measured 724 + 4."""
        tests = [
            {
                "test": "curl",
                "version": "8",
                "results": {"amd64": "reference_running", "s390x": "regression"},
            }
        ]
        row = self.row(tmp_path, tests=tests)
        assert row.count('class="cairn-retry"') == 2

    def test_waiting_links_to_the_stuck_row_it_waits_for(self, tmp_path):
        build(
            replay(
                [
                    opened(
                        stuck(
                            "a",
                            reasons=["waiting"],
                            tests=[],
                            waits_for=["b", "elsewhere"],
                        )
                    ),
                    opened(stuck("b")),
                ]
            ),
            healthy(),
            meta(a=PackageMetadata(teams=("t",))),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        page = (tmp_path / "migration/teams/t.html").read_text()
        row = page.split('id="a"')[1].split("</tr>")[0]
        assert 'href="../../migration/uploaders/no-uploader-recorded.html#b"' in row
        assert 'href="https://launchpad.net/ubuntu/+source/elsewhere"' in row

    def test_a_new_package_reads_none_to_version_with_a_tag(self, tmp_path):
        row = self.row(tmp_path, old_version="-", new_version="9.5.0-1")
        upload = row.split('data-heading="Upload"')[1].split("</td>")[0]
        assert ">none<" in upload
        assert "new package" not in upload
        new = upload.split("&rarr;")[1]
        assert "9.5.0-1" in new
        assert '<span class="p-chip__value">new</span>' in new


def test_no_page_links_to_britneys_excuses(tmp_path):
    """cairn replaces that page; it does not send readers back to it."""
    events = [opened(stuck()), opened(merge("libssh2")), opened(merge("other"))]
    owners = meta(
        libssh2=PackageMetadata(teams=("t",), publications=(pub("1.0-2"),)),
        other=PackageMetadata(teams=("t",)),
    )
    build(replay(events), healthy(), owners, out=tmp_path, now=NOW, series="stonking")
    for page in tmp_path.rglob("*.html"):
        assert "update_excuses" not in page.read_text(), page


def resolved_event(sig, ts):
    return Event.of(EventType.RESOLVED, sig, source="migration", ts=ts)


class TestUploaderNeverBorrowed:
    """Copilot review on #13: an absent version must not take the newest
    upload's uploader."""

    def test_an_unrecorded_version_has_no_uploader(self):
        owner = PackageMetadata(
            uploader="newest-uploader",
            publications=(pub("1.0-9", uploader="newest-uploader"),),
        )
        [row] = stuck_rows(replay([opened(stuck())]), meta(libssh2=owner), now=NOW)
        assert row.uploader is None
        [merge_row] = merge_rows(
            replay([opened(merge("libssh2"))]), meta(libssh2=owner), now=NOW
        )
        assert merge_row.uploader is None

    def test_an_old_snapshot_without_publications_still_falls_back(self):
        owner = PackageMetadata(uploader="kat")
        assert owner.uploader_of("anything") == "kat"


class TestUploadsArePerEpisode:
    """Copilot review on #13: migrating in between ends the count."""

    def test_a_resolve_and_reopen_starts_again(self):
        first = stuck(new_version="1.0-2")
        second = stuck(new_version="1.0-5")
        events = [
            opened(first, T0),
            resolved_event(first, T0 + timedelta(days=2)),
            opened(second, T0 + timedelta(days=10)),
        ]
        assert list(uploads_seen(events).values()) == [1]
        [row] = stuck_rows(replay(events), now=NOW, uploads=uploads_seen(events))
        assert row.uploads == 1
        assert row.occurrences == 2

    def test_reuploads_within_one_episode_still_count(self):
        events = [
            opened(stuck(new_version="1.0-2"), T0),
            updated(stuck(new_version="1.0-3"), T0 + timedelta(days=1)),
            updated(stuck(new_version="1.0-4"), T0 + timedelta(days=2)),
        ]
        assert list(uploads_seen(events).values()) == [3]

    def test_a_resolved_signal_has_no_count(self):
        sig = stuck()
        events = [opened(sig, T0), resolved_event(sig, T0 + timedelta(days=1))]
        assert uploads_seen(events) == {}


class TestWeeklyMovementFromEvents:
    """Copilot review on #13: replayed state keeps first_seen on reopen and
    clears resolved_at, so a reopening this week counted as neither."""

    def events(self):
        sig = stuck()
        return [
            opened(sig, NOW - timedelta(days=30)),
            resolved_event(sig, NOW - timedelta(days=3)),
            opened(sig, NOW - timedelta(days=1)),
        ]

    def test_a_package_that_left_and_returned_this_week_counts_both_ways(self):
        events = self.events()
        state = replay(events)
        overview = migration_overview(
            state,
            stuck_rows(state, now=NOW),
            [],
            now=NOW,
            history=History.of(events),
        )
        assert overview.opened_recently == 1
        assert overview.resolved_recently == 1

    def test_end_state_alone_would_have_missed_it(self):
        state = replay(self.events())
        overview = migration_overview(state, stuck_rows(state, now=NOW), [], now=NOW)
        assert (overview.opened_recently, overview.resolved_recently) == (0, 0)

    def test_the_merges_board_counts_from_events_too(self):
        from cairn.build.site import overview

        sig = merge("cron")
        events = [
            Event.of(EventType.OPENED, sig, source="merges", ts=NOW - timedelta(30)),
            Event.of(EventType.RESOLVED, sig, source="merges", ts=NOW - timedelta(3)),
            Event.of(EventType.OPENED, sig, source="merges", ts=NOW - timedelta(1)),
        ]
        state = replay(events)
        found = overview(
            state, merge_rows(state, now=NOW), {}, now=NOW, history=History.of(events)
        )
        assert (found.opened_recently, found.resolved_recently) == (1, 1)


class TestReviewFollowUps:
    def test_a_newer_merge_version_is_not_shown_as_blocked(self, tmp_path):
        """Copilot review on #13: a carried-forward verdict about 1.0-2 says
        nothing about 1.0-3."""
        events = [opened(stuck()), opened(merge("libssh2", version="1.0-3"))]
        owners = meta(libssh2=PackageMetadata(teams=("t",)))
        build(
            replay(events), healthy(), owners, out=tmp_path, now=NOW, series="stonking"
        )
        row = (tmp_path / "merges/teams/t.html").read_text().split('id="libssh2"')[1]
        row = row.split("</tr>")[0]
        assert ">stuck in proposed<" not in row
        assert ">proposed<" in row

    def test_leaving_the_list_is_not_called_migrating(self):
        html = render_migration(
            replay([opened(stuck(), ts=NOW - timedelta(days=8))]), healthy(), now=NOW
        )
        assert "left the list this week" in html
        assert "migrated this week" not in html

    def test_settling_is_described_as_age_only(self):
        html = render_migration(replay([opened(stuck())]), healthy(), now=NOW)
        assert "only waiting for tests" not in html


def test_a_stuck_page_has_no_footer_link_back(tmp_path):
    """The breadcrumb at the top already leads back to the board."""
    build(
        replay([opened(stuck())]),
        healthy(),
        meta(libssh2=PackageMetadata(teams=("t",))),
        out=tmp_path,
        now=NOW,
        series="stonking",
    )
    page = (tmp_path / "migration/teams/t.html").read_text()
    assert "Everything stuck in proposed" not in page
    assert 'href="../../migration/index.html">Proposed Queue</a> /' in page


class TestOwnershipWarningOnTheMigrationBoard:
    """Copilot review on #13: the stuck board routes by ownership too."""

    def test_says_so_when_ownership_is_old(self):
        old = Snapshot(collected_at=NOW - timedelta(days=5), packages={})
        html = render_migration(replay([opened(stuck())]), healthy(), old, now=NOW)
        assert "Ownership Data Is 5 Days Old" in html

    def test_says_so_when_ownership_was_never_collected(self):
        html = render_migration(
            replay([opened(stuck())]), healthy(), Snapshot(), now=NOW
        )
        assert "No Ownership Data" in html

    def test_quiet_when_ownership_is_fresh(self):
        html = render_migration(replay([opened(stuck())]), healthy(), meta(), now=NOW)
        assert "Ownership data is" not in html
        assert "No Ownership Data" not in html


class TestThirdReview:
    """Copilot's third review on #13."""

    def footer(self, html):
        return html.split("<footer")[1]

    def test_each_board_dates_its_own_data(self, tmp_path):
        """A fresh merges run must not vouch for stale migration data."""
        health = {
            "merges": SourceHealth("merges", last_attempt=NOW, last_success=NOW),
            "migration": SourceHealth(
                "migration",
                last_attempt=NOW,
                last_success=NOW - timedelta(days=3),
            ),
            "nbs": SourceHealth("nbs", last_attempt=NOW, last_success=NOW),
        }
        events = [opened(stuck()), opened(merge("libssh2"))]
        build(replay(events), health, meta(), out=tmp_path, now=NOW, series="stonking")
        merges = self.footer((tmp_path / "merges/index.html").read_text())
        stuck_page = self.footer((tmp_path / "migration/index.html").read_text())
        home = self.footer((tmp_path / "index.html").read_text())
        assert "Data collected 2026-10-01 12:00 UTC." in merges
        assert "Data collected 2026-09-28 12:00 UTC." in stuck_page
        assert "Data collected 2026-09-28 12:00 UTC." in home  # the oldest

    def test_a_board_whose_source_never_ran_says_so(self, tmp_path):
        health = {"merges": SourceHealth("merges", last_attempt=NOW, last_success=NOW)}
        build(
            replay([opened(stuck())]), health, meta(), out=tmp_path, now=NOW, series="s"
        )
        page = (tmp_path / "migration/index.html").read_text()
        assert "No data collected yet." in self.footer(page)

    def test_needs_merge_requires_debian_ahead_of_the_stuck_upload(self, tmp_path):
        """A carried-forward merge about an older upload says nothing here."""
        events = [
            opened(stuck(new_version="2.0-1ubuntu1")),
            opened(merge("libssh2", in_proposed=False, version="1.0-1ubuntu1")),
        ]
        build(
            replay(events),
            healthy(),
            meta(libssh2=PackageMetadata(teams=("t",))),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        row = (tmp_path / "migration/teams/t.html").read_text()
        row = row.split('id="libssh2"')[1].split("</tr>")[0]
        assert "needs merge" not in row  # Debian 2.0-1 is not ahead of 2.0-1ubuntu1

    def test_a_stuck_sync_does_not_need_a_merge(self, tmp_path):
        """No Ubuntu delta: syncing it is not a merge, whatever Debian has."""
        events = [
            opened(stuck(new_version="1.5-1")),
            opened(merge("libssh2", in_proposed=False, version="1.0-1ubuntu1")),
        ]
        build(
            replay(events),
            healthy(),
            meta(libssh2=PackageMetadata(teams=("t",))),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        row = (tmp_path / "migration/teams/t.html").read_text()
        row = row.split('id="libssh2"')[1].split("</tr>")[0]
        assert "needs merge" not in row

    def test_the_caption_does_not_claim_every_link_leaves(self, tmp_path):
        build(
            replay([opened(stuck())]),
            healthy(),
            meta(libssh2=PackageMetadata(teams=("t",))),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        page = (tmp_path / "migration/teams/t.html").read_text()
        caption = page.split('<table class="p-table--mobile-card cairn-stuck')[1]
        caption = caption.split("</caption>")[0]
        assert "Links open in a new tab" not in caption
        assert "Package, version, test and build links open in a new tab" in caption


def test_the_stuck_count_is_not_a_link_to_its_own_page(tmp_path):
    build(
        replay([opened(stuck())]),
        healthy(),
        meta(libssh2=PackageMetadata(teams=("t",))),
        out=tmp_path,
        now=NOW,
        series="stonking",
    )
    header = (tmp_path / "migration/teams/t.html").read_text()
    header = header.split("<h1")[1].split("</section>")[0]
    assert "1 stuck in proposed" in header
    assert 'href="#stuck"' not in header


def test_proposed_chips_name_the_two_states(tmp_path):
    """ "proposed" when nothing holds it; "stuck in proposed", linking to the
    board of that name, when britney does."""
    events = [
        opened(stuck("held", new_version="1.0-2")),
        opened(merge("held", version="1.0-2")),
        opened(merge("free", version="1.0-2")),
    ]
    owners = meta(
        held=PackageMetadata(teams=("t",)), free=PackageMetadata(teams=("t",))
    )
    build(replay(events), healthy(), owners, out=tmp_path, now=NOW, series="stonking")
    page = (tmp_path / "merges/teams/t.html").read_text()
    held = page.split('id="held"')[1].split("</tr>")[0]
    free = page.split('id="free"')[1].split("</tr>")[0]
    assert "#held" in chip(held, "stuck in proposed")
    assert '<span class="p-chip__value">proposed</span>' in free
    assert ">stuck in proposed<" not in free
    assert "·" not in page


def test_row_anchors_are_the_package_name(tmp_path):
    """The directory already names the board; the fragment needs no prefix."""
    events = [
        opened(stuck(new_version="1.0-2ubuntu1")),
        opened(merge("libssh2", version="1.0-2ubuntu1")),
    ]
    owners = meta(libssh2=PackageMetadata(teams=("t",)))
    build(replay(events), healthy(), owners, out=tmp_path, now=NOW, series="stonking")
    merges = (tmp_path / "merges/teams/t.html").read_text()
    stuck_page = (tmp_path / "migration/teams/t.html").read_text()
    assert 'href="../../migration/teams/t.html#libssh2"' in merges
    assert 'href="../../merges/teams/t.html#libssh2"' in stuck_page
    for page in (merges, stuck_page):
        assert 'id="merge-' not in page and 'id="stuck-' not in page


def test_page_section_ids_cannot_be_mistaken_for_a_package():
    """Row ids are package names, so a section id on an owner page must not
    be one. Measured on 1 Oct 2026: of the section ids, only "age" is also a
    source package, and it sits on the merges index, which has no rows."""
    import re
    from pathlib import Path

    templates = Path(__file__).parent.parent / "cairn/build/templates"
    owner_pages = ("base.html", "group.html", "migration_group.html", "_migration.html")
    ids = set()
    for name in owner_pages:
        ids |= set(re.findall(r'id="([a-z-]+)"', (templates / name).read_text()))
    assert ids <= {"navigation", "stuck", "blocking", "merges", "waiting-on-yours"}
    # The board front pages list every row, so their own sections use ids
    # with "_", which no Debian source name can contain. "age", the old
    # section id there, is a real package.
    for name in ("merges.html", "migration.html"):
        found = re.findall(r'id="([^"{]+)"', (templates / name).read_text())
        assert found and all("_" in i for i in found), (name, found)


class TestFourthReview:
    """Copilot's fourth review on #13: freshness is per board."""

    def health(self, *, merges_days=0, migration_days=0, migration=True):
        found = {
            "merges": SourceHealth(
                "merges",
                last_attempt=NOW,
                last_success=NOW - timedelta(days=merges_days),
            )
        }
        if migration:
            found["migration"] = SourceHealth(
                "migration",
                last_attempt=NOW,
                last_success=NOW - timedelta(days=migration_days),
            )
        return found

    def build(self, tmp_path, health):
        events = [opened(stuck()), opened(merge("libssh2"))]
        build(replay(events), health, meta(), out=tmp_path, now=NOW, series="stonking")
        return {
            name: (tmp_path / path).read_text()
            for name, path in (
                ("home", "index.html"),
                ("merges", "merges/index.html"),
                ("migration", "migration/index.html"),
            )
        }

    def banner(self, html):
        main = html.split("<main>")[1].split("<footer")[0]
        if "Data May Be Out of Date" not in main:
            return None
        return main.split("Data May Be Out of Date")[1].split("</p>")[0]

    def test_a_stale_migration_ingest_does_not_mark_merges_stale(self, tmp_path):
        pages = self.build(tmp_path, self.health(migration_days=3))
        assert self.banner(pages["merges"]) is None
        assert "migration" in self.banner(pages["migration"])
        assert "merges" not in self.banner(pages["migration"])
        assert "migration" in self.banner(pages["home"])

    def test_a_stale_merges_ingest_does_not_mark_migration_stale(self, tmp_path):
        pages = self.build(tmp_path, self.health(merges_days=3))
        assert self.banner(pages["migration"]) is None
        assert "merges" in self.banner(pages["merges"])

    def test_the_root_has_no_date_until_every_board_has_one(self, tmp_path):
        """Migration has never run: the root must not borrow merges' date."""
        pages = self.build(tmp_path, self.health(migration=False))
        assert "No data collected yet." in pages["home"].split("<footer")[1]
        assert "Data collected 2026-10-01" in pages["merges"].split("<footer")[1]
        assert "No data collected yet." in pages["migration"].split("<footer")[1]


class TestEveryPackageOnTheBoard:
    """Every row of a board on its front page, below the summary."""

    def built(self, tmp_path):
        events = [
            opened(stuck("libssh2")),
            opened(stuck("sudo")),
            opened(merge("cron", in_proposed=False)),
            opened(merge("grub2", in_proposed=False)),
        ]
        owners = meta(
            libssh2=PackageMetadata(teams=("a",)),
            sudo=PackageMetadata(package_sets=("core",)),
            cron=PackageMetadata(teams=("a",)),
        )
        build(
            replay(events), healthy(), owners, out=tmp_path, now=NOW, series="stonking"
        )
        return tmp_path

    def test_each_board_lists_every_package(self, tmp_path):
        out = self.built(tmp_path)
        merges = (out / "merges/index.html").read_text()
        stuck_page = (out / "migration/index.html").read_text()
        assert 'id="cron"' in merges and 'id="grub2"' in merges
        assert 'id="libssh2"' in stuck_page and 'id="sudo"' in stuck_page

    def test_every_ownership_column_is_shown(self, tmp_path):
        page = (self.built(tmp_path) / "migration/index.html").read_text()
        for heading in ("Uploader", "Subscribed team", "Package set"):
            assert f">{heading}</th>" in page

    def test_the_old_address_redirects(self, tmp_path):
        """all.html held the list until Oct 2026; links to it still work."""
        out = self.built(tmp_path)
        for board in ("merges", "migration"):
            moved = (out / f"{board}/all.html").read_text()
            assert '<meta http-equiv="refresh" content="0; url=index.html" />' in moved
            assert 'href="index.html"' in moved

    def test_the_total_opens_the_list_and_the_stuck_total_neither_tab(self, tmp_path):
        """User feedback: people expected the count to open the list. An
        empty query clears any filter set before. The stuck total spans
        both Stuck and Still settling, so it links to neither."""
        out = self.built(tmp_path)
        merges = (out / "merges/index.html").read_text()
        stats = merges.split('class="col-2 col-medium-2 col-small-2 cairn-stat"')[1]
        assert 'href="?#all_candidates"' in stats.split("</div>")[0]
        stuck = (out / "migration/index.html").read_text()
        stats = stuck.split('class="col-2 col-medium-2 col-small-2 cairn-stat"')[1]
        assert "href=" not in stats.split("</div>")[0]

    def test_links_from_the_board_resolve(self, tmp_path):
        import re

        out = self.built(tmp_path)
        for page in (out / "merges/index.html", out / "migration/index.html"):
            for href in re.findall(r'href="([^"#?]+)', page.read_text()):
                if href.startswith("http"):
                    continue
                assert (page.parent / href).resolve().exists(), (page, href)

    def test_an_empty_board_has_no_list(self, tmp_path):
        build(
            replay([opened(merge("cron", in_proposed=False))]),
            healthy(),
            meta(),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        index = (tmp_path / "migration/index.html").read_text()
        assert 'id="the_list"' not in index
        assert "Nothing is stuck in proposed" in index


class TestHoldingBackLinksToCairn:
    def page(self, tmp_path, owners):
        build(
            replay([opened(stuck())]),
            healthy(),
            owners,
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        page = (tmp_path / "holding/teams/tests.html").read_text()
        return page.split('id="blocking"')[1].split("</table>")[0]

    def test_links_to_the_uploaders_page_row(self, tmp_path):
        owners = meta(
            libssh2=PackageMetadata(publications=(pub("1.0-2", uploader="kat"),)),
            curl=PackageMetadata(teams=("tests",)),
        )
        cell = self.page(tmp_path, owners).split('data-heading="Holding back"')[1]
        cell = cell.split("</td>")[0]
        assert 'href="../../migration/uploaders/kat.html#libssh2"' in cell
        assert 'launchpad.net/ubuntu/+source/libssh2"' not in cell

    def test_links_on_the_same_page_when_the_owner_has_it(self, tmp_path):
        owners = meta(
            libssh2=PackageMetadata(teams=("tests",)),
            curl=PackageMetadata(teams=("tests",)),
        )
        cell = self.page(tmp_path, owners).split('data-heading="Holding back"')[1]
        assert (
            'href="../../migration/teams/tests.html#libssh2"' in cell.split("</td>")[0]
        )


def test_settling_says_what_it_means():
    html = render_migration(replay([opened(stuck())]), healthy(), now=NOW)
    assert "uploader's hands" not in html
    assert "uploaded to -proposed less than" in " ".join(html.split()).lower()


def test_old_and_new_version_share_one_line(tmp_path):
    """No block element between them: old → new reads on one line, and each
    version is kept whole so a long pair can only break after the arrow."""
    build(
        replay([opened(stuck(old_version="1:1.0-1", new_version="1:1.0-2"))]),
        healthy(),
        meta(libssh2=PackageMetadata(teams=("t",))),
        out=tmp_path,
        now=NOW,
        series="stonking",
    )
    page = (tmp_path / "migration/teams/t.html").read_text()
    cell = page.split('data-heading="Upload"')[1].split("</td>")[0]
    assert "<div" not in cell
    assert cell.count('class="cairn-version"') == 2
    old, new = cell.split('class="cairn-version"')[1:]
    assert "1:1.0-1" in old and "&rarr;" not in old
    assert "&rarr;</span>&nbsp;<a" in new and "1:1.0-2" in new


class TestPlusOneLink:
    def intro(self, tmp_path, events):
        build(
            replay(events),
            healthy(),
            meta(),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        index = (tmp_path / "migration/index.html").read_text()
        return index.split("<h1")[1].split("</section>")[0]

    def test_the_board_links_to_the_plus_one_queue(self, tmp_path):
        """The shift's queue, not the uploader page for Debian Syncs: +1
        looks after the whole archive, syncs being one part of it."""
        intro = self.intro(tmp_path, [opened(stuck())])
        assert 'href="../work/plus-one.html"' in intro
        assert (tmp_path / "work/plus-one.html").exists()

    def test_no_link_on_an_empty_board(self, tmp_path):
        intro = self.intro(tmp_path, [opened(merge("cron", in_proposed=False))])
        assert "+1" not in intro


class TestEveryExcuseIsShown:
    """Issue #18: what the ingester now carries reaches the page."""

    def page(self, tmp_path, **payload):
        build(
            replay([opened(stuck(**payload))]),
            healthy(),
            meta(libssh2=PackageMetadata(teams=("t",))),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        board = (tmp_path / "migration/index.html").read_text()
        row = board.split('id="libssh2"')[1].split("</tr>")[0]
        return row, (tmp_path / "packages/libssh2.html").read_text()

    def test_a_block_bug_is_linked_beside_its_reason(self, tmp_path):
        row, package = self.page(
            tmp_path, reasons=["block_bug"], tests=[], block_bugs=[2170615]
        )
        why = row.split('data-heading="Why it is held"')[1]
        assert "Blocked by a bug" in why
        assert 'href="https://bugs.launchpad.net/bugs/2170615"' in why
        assert "bugs/2170615" in package

    def test_uninstallable_says_why_by_kind_with_its_guide(self, tmp_path):
        issues = [
            {
                "kind": "component",
                "text": "a in main cannot depend on b in universe",
                "arches": ["amd64", "arm64"],
            },
            {
                "kind": "impossible",
                "text": "Impossible Depends: x -> c/1.0",
                "arches": ["amd64"],
            },
        ]
        row, _ = self.page(
            tmp_path, reasons=["uninstallable"], tests=[], depends_issues=issues
        )
        assert "a in main cannot depend on b in universe" in row
        assert "on amd64, arm64" in row
        assert "Impossible Depends: x -&gt; c/1.0" in row
        assert "#main-universe-binary-mismatch" in row
        assert "#impossible-depends" in row
        assert (
            "#migrating-makes-something-uninstallable" not in row
        )  # no such kind here

    def test_old_binaries_name_the_binaries(self, tmp_path):
        row, _ = self.page(
            tmp_path,
            reasons=["old_binaries"],
            tests=[],
            old_binaries={"0.8.1-1": ["libfoo1"]},
        )
        assert "Old binaries left" in row and "libfoo1" in row
        # Its guide is in the board's breakdown, as every reason's is.
        board = (tmp_path / "migration/index.html").read_text()
        why = board.split('id="why_stuck"')[1].split("</ul>")[0]
        assert "Old binaries left" in why
        assert "aa-package-removal/#removals-of-binary-packages" in why

    def test_a_source_held_per_architecture_says_where(self, tmp_path):
        row, package = self.page(tmp_path, architectures=["arm64", "armhf"])
        assert "held on arm64, armhf only" in row
        assert "on arm64, armhf only" in package

    def test_the_package_page_shows_update_excuse_bugs(self, tmp_path):
        _, package = self.page(tmp_path, bugs=[2072750])
        assert 'href="https://bugs.launchpad.net/bugs/2072750"' in package
        assert 'aria-describedby="term_excuse_bug"' in package
        assert 'id="term_excuse_bug"' in package

    def test_a_block_bug_recorded_without_its_number_links_to_launchpad(self, tmp_path):
        """Entries written before #18 have the reason and no bug number."""
        row, package = self.page(tmp_path, reasons=["block_bug"], tests=[])
        link = (
            'href="https://bugs.launchpad.net/ubuntu/+source/libssh2/+bugs'
            '?field.tag=block-proposed"'
        )
        why = row.split('data-heading="Why it is held"')[1]
        # The label itself is the link, marked as leaving the site.
        anchor = why.split(link)[1].split("</a>")[0]
        assert '>Blocked by a bug<i class="p-icon--external-link">' in anchor
        assert "its block-proposed bugs" not in why
        assert link in package

    def test_old_payloads_without_the_new_fields_still_render(self, tmp_path):
        """The log is append-only: every earlier shape is read forever."""
        row, _ = self.page(tmp_path, reasons=["block_bug", "uninstallable"], tests=[])
        assert "Blocked by a bug" in row and "Uninstallable" in row


class TestTestLogs:
    """Britney's page opens a run's log from its architecture; so does
    Cairn, with the test's history one link further along the line."""

    def line(self, tmp_path, **result):
        tests = [
            {
                "test": "curl",
                "version": "8.0-1",
                "results": {"amd64": "regression", "s390x": "regression"},
            }
            | result
        ]
        build(
            replay([opened(stuck(tests=tests))]),
            healthy(),
            meta(libssh2=PackageMetadata(teams=("t",))),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        page = (tmp_path / "migration/teams/t.html").read_text()
        return page.split('class="cairn-tests"')[1].split("</li>")[0]

    def test_an_architecture_opens_its_runs_log(self, tmp_path):
        line = self.line(tmp_path, logs={"amd64": "20261119_123757_215f9@"})
        assert (
            'href="https://autopkgtest.ubuntu.com/results/autopkgtest-stonking/'
            'stonking/amd64/c/curl/20261119_123757_215f9@/log.gz"'
        ) in line
        assert "log of curl" in line

    def test_without_a_run_id_it_opens_the_history_as_before(self, tmp_path):
        """Results recorded before ingest kept run ids."""
        line = self.line(tmp_path, logs={"amd64": "20261119_123757_215f9@"})
        assert (
            'href="https://autopkgtest.ubuntu.com/packages/c/curl/stonking/s390x"'
            in line
        )

    def test_the_history_is_one_link_after_the_results(self, tmp_path):
        line = self.line(tmp_path)
        history = line.split('class="cairn-test-history"')[1].split("</a>")[0]
        assert (
            # The package overview: a series alone is not a page there.
            'href="https://autopkgtest.ubuntu.com/packages/c/curl"' in history
        )
        assert ">history<" in history

    def test_the_log_url_matches_britneys(self):
        from cairn.build.site import autopkgtest_log_url

        assert autopkgtest_log_url(
            "libfoo", "tenacious", "ppc64el", "20261118_184551_b4a6d@"
        ) == (
            "https://autopkgtest.ubuntu.com/results/autopkgtest-tenacious/tenacious/"
            "ppc64el/libf/libfoo/20261118_184551_b4a6d@/log.gz"
        )


def test_the_test_history_link_does_not_style_the_package_history(tmp_path):
    """Review on #24: .cairn-history is the package page's history table."""
    from cairn.build.site import ASSETS

    css = (ASSETS / "cairn.css").read_text()
    assert "\n.cairn-history,\n" not in css
    assert ".cairn-test-history" in css
    build(
        replay([opened(stuck())]),
        healthy(),
        meta(libssh2=PackageMetadata(teams=("t",))),
        out=tmp_path,
        now=NOW,
        series="stonking",
    )
    board = (tmp_path / "migration/index.html").read_text()
    assert 'class="cairn-test-history"' in board
    assert 'class="cairn-history"' not in board


class TestSyncRequester:
    """Issue #14: a manual sync is listed under whoever asked for it, and
    stays with +1 maintenance."""

    def owners(self, **kwargs):
        return meta(
            libssh2=PackageMetadata(
                publications=(
                    PublishedVersion(
                        version="1.0-2",
                        pocket="Proposed",
                        uploader="sanvila",
                        signer=None,
                        **kwargs,
                    ),
                )
            ),
        )

    def test_a_requested_sync_is_routed_to_its_requester(self):
        [row] = stuck_rows(
            replay([opened(stuck())]), self.owners(requester="bdrung"), now=NOW
        )
        assert row.synced
        assert row.owner == "bdrung"
        assert row.origin == "requested"
        assert row.uploader == "sanvila"  # still the changelog person
        assert row.page == "migration/uploaders/bdrung.html"

    def test_an_auto_sync_stays_with_plus_one(self):
        [row] = stuck_rows(
            replay([opened(stuck())]), self.owners(auto_synced=True), now=NOW
        )
        assert row.owner == PLUS_ONE
        assert row.origin == "sync"

    def test_pages(self, tmp_path):
        build(
            replay([opened(stuck())]),
            healthy(),
            self.owners(requester="bdrung"),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        mine = (tmp_path / "migration/uploaders/bdrung.html").read_text()
        assert 'id="libssh2"' in mine
        assert "manually synced from Debian" in mine
        # Also +1 maintenance's: most requested syncs are bulk syncs.
        plus_one = tmp_path / "migration/uploaders/plus-one-maintenance.html"
        assert 'id="libssh2"' in plus_one.read_text()
        assert "manually synced; also with" in plus_one.read_text()
        board = (tmp_path / "migration/index.html").read_text()
        assert "manually synced; also with" in board
        assert 'data-f-origin="requested"' in board
        assert '<option value="requested">' in board
        page = (tmp_path / "packages/libssh2.html").read_text()
        assert "manually synced from Debian by" in page
        assert "Debian upload by sanvila" in page
        # Who looks after it: the requester and +1 maintenance, each once.
        owners = page.split("Who Looks After It")[1].split("</table>")[0]
        assert owners.count("uploaders/bdrung.html") == 1
        assert owners.count("uploaders/plus-one-maintenance.html") == 1
        assert "sanvila" not in owners
        assert "for a manual sync, whoever asked for it" in owners

    def test_an_auto_sync_says_so(self, tmp_path):
        build(
            replay([opened(stuck())]),
            healthy(),
            self.owners(auto_synced=True),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        board = (tmp_path / "migration/index.html").read_text()
        assert "auto-synced from sanvila" in board


def test_sync_fields_are_written_only_when_set(tmp_path):
    """So a snapshot from before them reads as "not known", not automatic."""
    plain = PublishedVersion(version="1.0-2", signer=None)
    assert "requester" not in plain.as_dict()
    assert "auto_synced" not in plain.as_dict()
    requested = PublishedVersion(version="1.0-2", signer=None, requester="bdrung")
    assert PublishedVersion.from_dict(requested.as_dict()) == requested
    auto = PublishedVersion(version="1.0-2", signer=None, auto_synced=True)
    assert PublishedVersion.from_dict(auto.as_dict()) == auto


class TestTriedAndSkipped:
    """Candidates britney tried and backed out of, from its update output."""

    def detail(self, run=None, **packages):
        found = {
            "packages": {
                name: {"new_version": "1.0-2", "tests": [], "breaks": breaks}
                for name, breaks in packages.items()
            }
        }
        found["run"] = (
            {
                "generated": "2026-10-01T11:00:00+00:00",
                "architectures": ["amd64", "s390x"],
                "considered": 9,
                "before": {"amd64": 3, "s390x": 5},
                "after": {"amd64": 2, "s390x": 5},
                "accepted": [
                    {
                        "item": "ccache",
                        "migrated": True,
                        "old_version": "1",
                        "new_version": "2",
                    },
                    {"item": "dz6/armhf", "migrated": True},
                    {"item": "-libold1/i386", "migrated": True},
                ],
                "old_libraries": [
                    {
                        "binary": "kmc",
                        "arches": ["amd64v3"],
                        "breaks": [self.attempt("amd64v3", ("iva", ["iva"]))],
                    }
                ],
            }
            if run is None
            else run
        )
        return found

    def attempt(self, arch, *broken, tries=1):
        found = {
            "item": "x",
            "arch": arch,
            "broken": [{"source": s, "binaries": list(b)} for s, b in broken],
        }
        if tries > 1:
            found["tries"] = tries
        return found

    def site(self, tmp_path, detail, *signals):
        events = [opened(s) for s in signals]
        run = (detail or {}).get("run")
        if run is not None and "skipped" not in run:
            # The run names what it skipped: the skipped signals here.
            run["skipped"] = sorted(
                s.source_package
                for s in signals
                if "breaks_installs" in s.payload["reasons"]
            )
        build(
            replay(events),
            healthy(),
            meta(**{s.source_package: PackageMetadata(teams=("t",)) for s in signals}),
            out=tmp_path,
            now=NOW,
            series="stonking",
            migration_detail=detail,
        )
        return (tmp_path / "migration/index.html").read_text()

    def uo(self, tmp_path):
        return (tmp_path / "migration/update-output.html").read_text()

    def skipped(self, name, days=20):
        return stuck(name, days=days, reasons=["breaks_installs"], tests=[])

    def test_the_row_lists_what_would_break(self, tmp_path):
        """python-pathable, 26 Nov 2026: a list to scan, not a sentence."""
        detail = self.detail(
            **{
                "python-pathable": [
                    self.attempt(
                        "amd64",
                        ("python-jsonschema-path", ["python3-jsonschema-path"]),
                        ("python-openapi-core", ["a", "b"]),
                    )
                ]
            }
        )
        page = self.site(tmp_path, detail, self.skipped("python-pathable"))
        row = page.split('id="python-pathable"')[1].split("</tr>")[0]
        assert "On <strong>amd64</strong>" in row
        items = row.split('class="cairn-tests"')[1].split("</ul>")[0]
        assert items.count("<li>") == 2
        assert ">python-jsonschema-path<" in items
        assert "(2 binaries)" in items
        assert "update-output.html#how_to_read" in row

    def test_its_own_binaries_are_said_so(self, tmp_path):
        """The perl rebuilds on s390x: the new binary itself would not
        install."""
        detail = self.detail(perl1=[self.attempt("s390x", ("perl1", ["libperl1"]))])
        page = self.site(tmp_path, detail, self.skipped("perl1"))
        row = page.split('id="perl1"')[1].split("</tr>")[0]
        assert "its own binaries would not install" in row
        assert "<li>libperl1</li>" in row

    def test_a_broken_package_that_is_stuck_links_to_its_row(self, tmp_path):
        detail = self.detail(a=[self.attempt("amd64", ("b", ["libb1"]))], b=[])
        page = self.site(tmp_path, detail, self.skipped("a"), stuck("b"))
        row = page.split('id="a"')[1].split("</tr>")[0]
        assert 'href="../migration/uploaders/no-uploader-recorded.html#b">b</a>' in row

    def test_long_lists_fold_on_the_package_page(self, tmp_path):
        """The board links "N more"; the package page folds the rest under
        Show more / Show less rather than filling the screen."""
        broken = [(f"s{i}", [f"lib{i}"]) for i in range(8)]
        detail = self.detail(a=[self.attempt("s390x", *broken)])
        board = self.site(tmp_path, detail, self.skipped("a"))
        row = board.split('id="a"')[1].split("</tr>")[0]
        assert ">s4<" in row and ">s5<" not in row
        assert 'packages/a.html#why_held">3 more' in row
        why = (tmp_path / "packages/a.html").read_text().split('id="why_held"')[1]
        shown, folded = why.split('<details class="cairn-expand">', 1)
        assert ">s4<" in shown and ">s5<" not in shown
        assert "Show 3 more packages" in folded and "Show less" in folded
        assert ">s7<" in folded

    def test_failing_tests_fold_the_same_way(self, tmp_path):
        many = [
            {"test": f"t{i}", "version": "1", "results": {"s390x": "regression"}}
            for i in range(7)
        ]
        self.site(tmp_path, None, stuck(tests=many))
        why = (tmp_path / "packages/libssh2.html").read_text().split('id="why_held"')[1]
        assert "Show 2 more failing tests" in why

    def test_the_update_output_lists_skipped_first(self, tmp_path):
        detail = self.detail(
            a=[self.attempt("s390x", ("common", ["libc1"]), tries=3)],
            b=[self.attempt("s390x", ("common", ["libc1"]))],
            c=[self.attempt("amd64", ("other", ["libo"]))],
        )
        self.site(
            tmp_path,
            detail,
            self.skipped("a", days=30),
            self.skipped("b"),
            self.skipped("c"),
            stuck("held"),
        )
        page = self.uo(tmp_path)
        tabs = re.findall(r'data-tab="(\w+)"', page)
        assert tabs == ["uo_skipped", "uo_migrated", "uo_old_libraries", "uo_stats"]
        assert '>Skipped (<span data-tab-count="uo_skipped">3</span>)<' in page
        skipped = page.split('id="uo_skipped"')[1].split('id="uo_migrated"')[0]
        assert skipped.count("data-filter\n") == 3
        assert 'id="held"' not in skipped
        assert skipped.index('id="a"') < skipped.index('id="b"')
        row = skipped.split('id="a"')[1].split("</tr>")[0]
        assert (
            '<td data-heading="Tries" class="u-align--right" data-sort="3">3</td>'
            in row
        )

    def test_breaks_first_on_says_what_was_and_was_not_checked(self, tmp_path):
        """Britney stops at the first architecture that gets worse: the
        earlier ones passed, the later ones were never checked."""
        run = self.detail()["run"] | {
            "architectures": ["amd64", "arm64", "s390x"],
        }
        detail = self.detail(
            run=run,
            a=[self.attempt("arm64", ("x", ["libx"])) | {"item": "a"}],
            b=[self.attempt("arm64", ("x", ["libx"])) | {"item": "b/arm64"}],
        )
        self.site(tmp_path, detail, self.skipped("a"), self.skipped("b"))
        skipped = self.uo(tmp_path).split('id="uo_skipped"')[1]
        cell = skipped.split('id="a"')[1].split('data-heading="What would')[0]
        assert "<strong>arm64</strong>" in cell
        assert "Passed on amd64." in cell and "Not checked on s390x." in cell
        # An item on one architecture is checked there alone.
        cell = skipped.split('id="b"')[1].split('data-heading="What would')[0]
        assert "<strong>arm64</strong>" in cell and "Passed on" not in cell

    def test_the_run_summary_and_how_to_read(self, tmp_path):
        self.site(tmp_path, self.detail(a=[]), self.skipped("a"))
        page = self.uo(tmp_path)
        assert "britney set out to try 9 items" in page
        assert "8 before the run, 7 after" in page
        how = page.split('id="how_to_read"')[1].split("</details>")[0]
        for line in ("recur:", "trying:", "accepted:", "skipped:", "got:", "final:"):
            assert f"<code>{line}</code>" in how

    def test_what_migrated(self, tmp_path):
        self.site(tmp_path, self.detail(a=[]), self.skipped("a"))
        migrated = self.uo(tmp_path).split('id="uo_migrated"')[1]
        migrated = migrated.split('id="uo_old_libraries"')[0]
        assert "<code>1</code>" in migrated and "<code>2</code>" in migrated
        assert "The upload, on armhf only" in migrated
        assert "Removed from stonking on i386" in migrated

    def test_old_libraries_say_what_still_needs_them(self, tmp_path):
        self.site(tmp_path, self.detail(a=[]), self.skipped("a"))
        old = (
            self.uo(tmp_path)
            .split('id="uo_old_libraries"')[1]
            .split('id="uo_stats"')[0]
        )
        assert "<code>kmc</code>" in old and "amd64v3" in old and "iva" in old

    def test_statistics_come_last(self, tmp_path):
        detail = self.detail(
            a=[self.attempt("s390x", ("common", ["libc1"]))],
            b=[self.attempt("s390x", ("common", ["libc1"]), ("rare", ["r"]))],
        )
        self.site(tmp_path, detail, self.skipped("a"), self.skipped("b"))
        page = self.uo(tmp_path)
        assert page.index('id="uo_skipped"') < page.index('id="uo_stats"')
        ranked = page.split('id="most_broken"')[1].split("</ol>")[0]
        assert ranked.index("common") < ranked.index("rare")
        assert "in the way of a, b" in ranked

    def test_a_run_that_does_not_match_the_log_is_not_shown(self, tmp_path):
        """Review on #30: detail left by an earlier run beside newer signals
        must not be presented as their outcome."""
        detail = self.detail(a=[self.attempt("s390x", ("x", ["libx"]))])
        detail["run"]["skipped"] = ["something-else"]
        self.site(tmp_path, detail, self.skipped("a"))
        page = self.uo(tmp_path)
        assert "does not match the latest excuses" in page
        assert 'id="uo_skipped"' not in page

    def test_a_refused_attempt_is_shown_not_called_unavailable(self, tmp_path):
        """Review on #30: will_attempt also covers an attempt britney
        refused, whose error the detail keeps."""
        refused = {"item": "a", "arch": "", "broken": [], "error": "Boom('x')"}
        detail = self.detail(a=[refused])
        board = self.site(
            tmp_path, detail, stuck("a", reasons=["will_attempt"], tests=[])
        )
        row = board.split('id="a"')[1].split("</tr>")[0]
        assert "Britney refused to try it: <code>Boom(&#39;x&#39;)</code>" in row
        assert "no record of the attempt" not in row

    def test_will_attempt_without_a_record_does_not_blame_the_log(self, tmp_path):
        board = self.site(
            tmp_path, None, stuck("a", reasons=["will_attempt"], tests=[])
        )
        row = board.split('id="a"')[1].split("</tr>")[0]
        assert "has no record of the attempt" in row
        assert "was not available" not in row

    def test_without_the_run_log_the_page_says_so(self, tmp_path):
        self.site(tmp_path, None, self.skipped("a"))
        page = self.uo(tmp_path)
        assert "has no update output from britney's last run" in page
        assert 'id="uo_skipped"' not in page


class TestAwaitedArchitectureItems:
    """29 Nov 2026: britney's blocked-by named "cccl-13-4/amd64", an item
    rather than a source, and the build failed writing
    packages/cccl-13-4/amd64.html, so nothing was published."""

    def build(self, tmp_path):
        waiting = stuck(
            "cuda-meta-13-4",
            reasons=["waiting"],
            tests=[],
            waits_for=["cccl-13-4/amd64", "cuda-cudart-13-4", "-gone/arm64"],
        )
        build(
            replay([opened(waiting), opened(stuck("cccl-13-4"))]),
            healthy(),
            meta(**{"cccl-13-4": PackageMetadata(teams=("t",))}),
            out=tmp_path,
            now=NOW,
            series="stonking",
        )
        return tmp_path

    def test_the_build_succeeds_with_no_path_from_an_item(self, tmp_path):
        out = self.build(tmp_path)
        assert not (out / "packages/cccl-13-4").exists()
        assert (out / "packages/cccl-13-4.html").exists()

    def test_the_awaited_source_holds_the_upload_back(self, tmp_path):
        out = self.build(tmp_path)
        page = (out / "packages/cccl-13-4.html").read_text()
        assert "cuda-meta-13-4" in page
        assert (out / "holding/teams/t.html").exists()

    def test_the_row_names_the_source_and_its_architecture(self, tmp_path):
        out = self.build(tmp_path)
        board = (out / "migration/index.html").read_text()
        row = board.split('id="cuda-meta-13-4"')[1].split("</tr>")[0]
        assert ">cccl-13-4</a>" in row
        assert "on amd64" in row
        assert "cccl-13-4/amd64" not in row


def test_a_name_no_source_can_have_gets_no_page(tmp_path):
    """Whatever slips through, one bad name must not fail the whole site."""
    from cairn.build.site import History, package_views
    from cairn.ingest.metadata import Snapshot

    sig = stuck("a/b")
    views = package_views([], [], [], Snapshot(), History.of([opened(sig)]))
    assert "a/b" not in views


def test_ownership_is_collected_for_the_awaited_source():
    from cairn.ingest.migration import referenced_packages

    sig = stuck("cuda-meta-13-4", waits_for=["cccl-13-4/amd64"], tests=[])
    assert "cccl-13-4" in referenced_packages(sig)
    assert "cccl-13-4/amd64" not in referenced_packages(sig)
