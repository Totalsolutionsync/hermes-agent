"""``turn_origin`` admitted with a wake self-post reaches the persisted user row of the turn that executes it;
a turn without one (a person's) persists none."""
from types import SimpleNamespace

import pytest

from gateway.session_api_turn import admit_api_turn, api_execution, prepare_api_execution


def _turn(owner, session_id):
    from gateway.run_turn_runner import TurnRunner
    from gateway.turn_context import TurnContext
    return TurnRunner(SimpleNamespace(session_authority=None, _consume_pending_native_image_paths=lambda key: []),
                      TurnContext(message='hello', session_id=session_id, session_key='api',
                                  source=SimpleNamespace(user_id='u', user_name='U', is_bot=False)))


def test_turn_runner_persists_the_admitted_turn_origin_on_the_user_row(api, owner):
    _, ref, row = admit_api_turn(api, session_id='origin-hop', user_message='[ASYNC DELEGATION BATCH COMPLETE]',
                                 conversation_history=[], turn_origin='system_notice')
    seen = []

    def run(message, *, persist_user_display_metadata=None, **kwargs):
        seen.append(persist_user_display_metadata)
        return {'final_response': 'ok'}
    for payload in (row['payload'], {'text': 'human'}):
        token = api_execution.set(prepare_api_execution(owner, ref, payload))
        try:
            _turn(owner, ref.session_id)._run_conversation_with_approval(
                SimpleNamespace(run_conversation=run), [], None, None, None)
        finally:
            api_execution.reset(token)
    assert seen == [{'turn_origin': 'system_notice'}, None]


def test_an_unknown_turn_origin_is_refused_at_admission_check(api, owner):
    from hermes_state_runtime import RuntimeStoreError
    _, ref, row = admit_api_turn(api, session_id='origin-bad', user_message='x', conversation_history=[],
                                 turn_origin='system_notice')
    row['payload']['api_turn_v1']['turn_origin'] = 'admin'
    with pytest.raises(RuntimeStoreError):
        prepare_api_execution(owner, ref, row['payload'])
