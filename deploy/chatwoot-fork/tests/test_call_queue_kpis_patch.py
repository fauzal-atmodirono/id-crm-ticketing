"""Fork patch 0102 (RFP 4.63/4.66, B-IVR-09): call-queue KPI cards on the
Agents report, from the optional `queue` block of /metrics/callcenter that the
existing getCallCentre() already passes through untouched. Content test only;
the vite build is proven by Cloud Build. AgentReportsIndex.vue is upstream, so
its two hunks are checked here by their added lines, not by simulate_patch_chain.
"""
from pathlib import Path

FORK = Path(__file__).resolve().parent.parent
P0102 = FORK / "patches" / "0102-call-queue-kpis.patch"
BASE = "app/javascript/dashboard/routes/dashboard/settings/reports/"
SECTION = BASE + "components/proton/ProtonCallQueueSection.vue"
INDEX = BASE + "AgentReportsIndex.vue"


def _added(path: str) -> str:
    out, cur = [], None
    for line in P0102.read_text().splitlines():
        if line.startswith("diff --git "):
            cur = line.split(" b/", 1)[1]
        elif cur == path and line.startswith("+") and not line.startswith("+++"):
            out.append(line[1:])
    return "\n".join(out)


def test_queue_cards_and_definitions():
    s = _added(SECTION)
    for title in (
        "Calls offered",
        "Answered within 20 seconds",
        "Abandoned in queue",
        "Average wait",
        "Longest wait",
        "Sent to voicemail",
    ):
        assert title in s, title
    assert "getCallCentre" in s
    assert ".queue" in s
    assert "v-html" not in s
    assert "Queue figures start once call queueing is switched on." in s
    # the wait cards cover answered calls only, and say so
    assert "Time answered callers waited before an agent picked up" in s


def test_zero_offered_shows_a_dash_not_nan():
    s = _added(SECTION)
    assert "whole > 0" in s
    assert "'—'" in s


def test_failed_read_has_its_own_sentence_and_no_zeros():
    s = _added(SECTION)
    assert "Queue figures could not be loaded." in s
    assert "ok === false" in s or "!q.ok" in s or "ok !== true" in s


def test_waits_are_weighted_by_answered_and_formatted():
    s = _added(SECTION)
    assert "avg_queue_seconds" in s and "answered" in s
    assert "max_queue_seconds" in s
    assert " min " in s and " s'" in s or " s`" in s


def test_mounted_next_to_the_placeholder_which_stays():
    idx = _added(INDEX)
    assert "import ProtonCallQueueSection" in idx
    assert "<ProtonCallQueueSection />" in idx
    assert "ProtonCallCentrePlaceholder" not in idx
    text = P0102.read_text()
    assert not [l for l in text.splitlines() if l.startswith("-") and not l.startswith("---")]
    files = [l.split(" b/", 1)[1] for l in text.splitlines() if l.startswith("diff --git ")]
    assert files == [INDEX, SECTION]


def test_sorts_after_0034_which_it_builds_on():
    names = sorted(p.name for p in (FORK / "patches").glob("*.patch"))
    assert names.index("0034-reporting-extensions.patch") < names.index(P0102.name)


def test_caption_says_what_each_abandoned_figure_counts():
    """Final review (deferred line 63): the call log's abandoned-call rate keeps
    each call's first-ring result, so it can differ from "Abandoned in queue".
    A caption says what each counts, in plain words."""
    s = " ".join(_added(SECTION).split())  # template text wraps freely
    assert "from the moment it first rang an agent" in s
    assert "hung up before anyone picked up" in s
    assert "first ring only" in s and "can differ" in s
    for word in ("API", "webhook", "PHONE_", "Twilio"):
        assert word not in s.split("<template>", 1)[1], word
    # Only once the figures are shown (not over the "switched off" sentence).
    assert "<p v-if=\"state === 'ready'\"" in s


def test_offered_and_waits_count_from_the_first_ring():
    """Final review C1: a call is offered from its first ring, and the waits run
    from that ring."""
    s = _added(SECTION)
    assert "Calls that rang an agent" in s
    assert "within 20 seconds of the first ring" in s
    assert "counted from the first ring" in s
