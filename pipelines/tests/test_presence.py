from data_dashboards.framework.presence import PresenceEvent, diff_presence


def test_new_changed_and_gone_on_complete_listing():
    prev = {"a": "h1", "b": "h2", "c": "h3"}
    cur = {"a": "h1", "b": "h2x", "d": "h4"}
    assert diff_presence(prev, cur, complete=True) == [
        PresenceEvent("b", "changed", "h2x"),
        PresenceEvent("d", "appeared", "h4"),
        PresenceEvent("c", "disappeared", None),
    ]


def test_incomplete_listing_never_marks_disappearance():
    events = diff_presence({"a": "h1", "c": "h3"}, {"a": "h1"}, complete=False)
    assert events == []


def test_reappearance_after_disappearance_is_an_appearance():
    # After "c" disappeared it is no longer in the present set, so seeing it again is "appeared".
    assert diff_presence({}, {"c": "h3"}, complete=True) == [PresenceEvent("c", "appeared", "h3")]


def test_unchanged_listing_writes_nothing():
    state = {"a": "h1", "b": "h2"}
    assert diff_presence(state, dict(state), complete=True) == []
