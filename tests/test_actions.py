from bitwarden_autofiller.filling.actions import (
    DEFAULT_ACTION_TEXT,
    DEFAULT_ACTIONS,
    Action,
    group_account_actions,
    parse_action_sequence,
)


def test_documented_fill_sequence_has_stable_meaning() -> None:
    assert parse_action_sequence(DEFAULT_ACTION_TEXT) == (
        Action.FIRST,
        Action.HINT,
        Action.USERNAME,
        Action.TYPE,
        Action.TAB,
        Action.PASSWORD,
        Action.TYPE,
        Action.ENTER,
        Action.TOTP,
        Action.COPY,
    )


def test_fill_sequence_is_case_insensitive_and_ignores_spacing() -> None:
    assert parse_action_sequence(" c 1 a ") == (
        Action.FIRST,
        Action.USERNAME,
        Action.NEXT,
    )


def test_fill_sequence_rejects_unknown_actions() -> None:
    try:
        parse_action_sequence("1?")
    except ValueError as error:
        assert "?" in str(error)
    else:
        raise AssertionError("Unknown fill actions must be rejected")


def test_default_sequence_selects_the_first_account_and_keeps_fill_order() -> None:
    groups = group_account_actions(DEFAULT_ACTIONS, 3)

    assert len(groups) == 1
    assert groups[0].account_index == 0
    assert groups[0].actions == (
        Action.USERNAME,
        Action.TYPE,
        Action.TAB,
        Action.PASSWORD,
        Action.TYPE,
        Action.ENTER,
        Action.TOTP,
        Action.COPY,
    )


def test_hint_action_selects_hint_only_when_available() -> None:
    actions = parse_action_sequence("CAE147")

    without_hint = group_account_actions(actions, 3)
    with_hint = group_account_actions(actions, 3, hinted_account_index=2)

    assert [(group.account_index, group.actions) for group in without_hint] == [
        (1, (Action.USERNAME, Action.TYPE, Action.TAB))
    ]
    assert [(group.account_index, group.actions) for group in with_hint] == [
        (2, (Action.USERNAME, Action.TYPE, Action.TAB))
    ]


def test_hint_action_splits_groups_only_when_a_hint_exists() -> None:
    actions = parse_action_sequence("1E2")

    assert [
        (group.account_index, group.actions)
        for group in group_account_actions(actions, 3)
    ] == [(0, (Action.USERNAME, Action.PASSWORD))]
    assert [
        (group.account_index, group.actions)
        for group in group_account_actions(actions, 3, hinted_account_index=2)
    ] == [
        (0, (Action.USERNAME,)),
        (2, (Action.PASSWORD,)),
    ]


def test_navigation_splits_fill_actions_between_selected_accounts() -> None:
    groups = group_account_actions(parse_action_sequence("1A2D3"), 3)

    assert [(group.account_index, group.actions) for group in groups] == [
        (0, (Action.USERNAME,)),
        (1, (Action.PASSWORD,)),
        (2, (Action.TOTP,)),
    ]


def test_navigation_wraps_and_empty_vault_has_no_groups() -> None:
    assert group_account_actions(parse_action_sequence("B1"), 3)[0].account_index == 2
    assert group_account_actions(parse_action_sequence("1"), 0) == ()
