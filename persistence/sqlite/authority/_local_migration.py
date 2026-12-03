"""The legacy arm of a local reservation: binding an unrouted pre-authority row to its new receipt inside the
reservation's write. Its owner and a client app's label read through the caller's ``OwnerRule``, ``owner``."""

import json
import time

from persistence.core.errors import AuthorityRefusal
from session_rules.legacy_local import binding_names, client_history_row, validate_legacy_row

from ._runtime import _json


def bind_legacy_target(holder, conn, receipt, owner=None):
    target = receipt['legacy_session_id']
    if target != receipt['session_id']:
        raise AuthorityRefusal('storage_unavailable')
    row = conn.execute('SELECT * FROM sessions WHERE id=?', (target,)).fetchone()
    if row is None:
        raise AuthorityRefusal('not_found')
    from ..conversation._store.sessions import _own_profile_name
    validate_legacy_row(_own_profile_name(holder), dict(row), subject=receipt['principal_id'], rule=owner)
    from ._binding_history import BINDING_PREFIX
    imported = conn.execute('SELECT value FROM state_meta WHERE key=?', (BINDING_PREFIX + target,)).fetchone()
    if imported and not binding_names(imported[0], receipt['principal_id'], owner):
        raise AuthorityRefusal('permission_denied')
    from ..conversation._store.compression import _CHAIN_STEP_SQL
    if conn.execute(_CHAIN_STEP_SQL, (target,)).fetchone() is not None:
        raise AuthorityRefusal('admission_conflict')
    from ._runtime_guards import require_idle
    require_idle(holder, conn, [target])
    from ..conversation._store.compression import _session_turn_lease_key_on_conn
    root = _session_turn_lease_key_on_conn(holder, conn, target)
    if conn.execute('SELECT 1 FROM session_turn_leases WHERE conversation_id=? AND expires_at>?',
                    (root, time.time())).fetchone():
        raise AuthorityRefusal('runtime_coordination_required')
    from ..conversation._store.local_migration import LEGACY_PREFIX
    key = LEGACY_PREFIX + target
    if conn.execute('SELECT 1 FROM state_meta WHERE key=?', (key,)).fetchone():
        raise AuthorityRefusal('storage_unavailable')
    source = receipt['entry']['origin']
    # Binding is a read-side claim: the row keeps main's ``source`` label and its end stamp. The first
    # admitted turn reopens it (``reopen_local_session``), exactly as the classic surfaces did. A client
    # app's own label is the exception: bound, the row has a route, so the label alone would read it as
    # a messaging chat; it becomes the Desktop chat it resumes as (``created_source`` keeps provenance).
    label = 'desktop' if client_history_row(dict(row), owner) else row['source']
    conn.execute('UPDATE sessions SET source=?,session_key=?,chat_id=?,user_id=?,chat_type=?,origin_json=? WHERE id=?',
                 (label, receipt['route'], receipt['session_id'], receipt['principal_id'], 'dm', _json(source), target))
    conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)', (key, _json({
        'session_id': receipt['session_id'], 'profile_id': receipt['profile_id'],
        'principal_id': receipt['principal_id'], 'legacy_session_id': target})))


def note_desktop_cron_result(holder, epoch, sid, subject, delivery_id, text, diagnostic, gate):
    """Store a finished note without taking the old Desktop writer's route or model policy."""
    from persistence.authority.admissions import raise_gate
    from ..conversation._store.detached_results import append_completion_note
    from ..conversation._store.local import API_BINDING_PREFIX, POLICY_PREFIX
    from ..conversation._store.local_migration import LEGACY_PREFIX
    from ..conversation._store.retirement import RETIRED_PREFIX
    from ..conversation._store.sessions import _own_profile_name
    from ._binding_history import BINDING_PREFIX
    from ._runtime import _epoch, _session
    from ._runtime_guards import require_idle

    def guard(conn):
        _epoch(conn, epoch)
        raise_gate(gate)
        row = _session(conn, sid)
        if row['source'] != 'desktop' or not subject or row['user_id'] != subject:
            raise AuthorityRefusal('permission_denied')
        validate_legacy_row(_own_profile_name(holder), dict(row), subject=subject)
        # Even an unreadable receipt remains the canonical owner's. Never use an absent
        # route column as authority to bypass that owner or the import/deletion fences.
        keys = tuple(prefix + sid for prefix in (POLICY_PREFIX, LEGACY_PREFIX, BINDING_PREFIX,
                                                 API_BINDING_PREFIX, RETIRED_PREFIX))
        if conn.execute('SELECT 1 FROM state_meta WHERE key IN (?,?,?,?,?)', keys).fetchone():
            raise AuthorityRefusal('admission_conflict')
        require_idle(holder, conn, [sid])

    metadata = {'display_text': text, 'notification_category': 'diagnostic' if diagnostic else 'result'}
    append_completion_note(holder, sid, delivery_id, text, 'internal_notification', metadata, guard=guard)
