"""Retire delivered transport files without discarding communication history."""
import json
import time


def received(message, **extra):
    """A durable identity/fingerprint is enough to reject conflicting replays."""
    from loop_anything.runtime.model import digest
    return dict({k:message[k] for k in ('id','request_id','group_id','kind','sender','target','assignment_id','at') if k in message},
                _message_digest=digest(message), **extra)


def matches(record, message):
    from loop_anything.runtime.model import digest
    if '_message_digest' in record:return record['_message_digest']==digest(message)
    return record.get('message',record)==message if record.get('rejected') else record==message


def enqueue(db, message):
    db.execute('INSERT OR IGNORE INTO communication_archive_queue VALUES (?,?)',
               (message['id'], json.dumps(message)))


def retire(db, where, parameters):
    # Callers supply only internal SQL predicates. Journal before removing retries.
    rows = db.execute('SELECT document FROM communication_outbox WHERE ' + where, parameters).fetchall()
    for row in rows:
        enqueue(db, json.loads(row[0]))
    db.execute('DELETE FROM communication_outbox WHERE ' + where, parameters)


def acknowledge(db, receipt):
    row = db.execute('SELECT document FROM communication_outbox WHERE id=?',
                     (receipt['payload']['message_id'],)).fetchone()
    if not row:return
    message = json.loads(row[0])
    expected = dict(sender=message['target'], target=message['sender'],
                    group_id=message['group_id'], request_id=message['request_id'],
                    assignment_id=message.get('assignment_id'))
    if any(receipt.get(key) != value for key, value in expected.items()):
        from loop_anything.runtime.model import Conflict
        raise Conflict('Receipt does not match the pending publication')
    retire(db, 'id=?', (message['id'],))


def drain(comm, root, group_id):
    """Archive from durable content first, then remove the hot copy, then the journal."""
    with comm.store.connection() as db:
        instance = comm.settings(db)['instance_id']
        messages = [json.loads(r[0]) for r in db.execute(
            """SELECT document FROM communication_archive_queue WHERE json_extract(document,'$.group_id')=?
            AND ((json_extract(document,'$.kind')='ack' AND json_extract(document,'$.target')=?)
              OR (json_extract(document,'$.kind')!='ack' AND json_extract(document,'$.sender')=?)
              OR (json_extract(document,'$.kind') IN ('dispatch','cancel','input') AND json_extract(document,'$.target')=?))""", (group_id, instance, instance, instance))]
    for message in messages:
        try:
            archive(root, message)
            with comm.transaction() as db:
                db.execute('DELETE FROM communication_archive_queue WHERE id=?', (message['id'],))
        except (OSError, ValueError) as exc:
            comm.transport_error = "Message archive pending: " + str(exc)


def archive(root, message):
    from loop_anything.runtime.communication import identifier, publish_message
    ident, target = identifier(message['id']), identifier(message['target'])
    day = time.strftime('%Y-%m-%d', time.gmtime(message.get('at', 0)))
    destination = root / 'archive' / day / target / (ident + '.json')
    publish_message(destination, message)
    source = root / 'messages' / target / (ident + '.json')
    source.unlink(missing_ok=True)


def drain_media(comm, media, group_id):
    """Retain cloud history outside the active bucket; do not duplicate it locally."""
    with comm.store.connection() as db:
        instance=comm.settings(db)['instance_id']
        messages = [json.loads(r[0]) for r in db.execute(
            """SELECT document FROM communication_archive_queue WHERE json_extract(document,'$.group_id')=?
            AND ((json_extract(document,'$.kind')='ack' AND json_extract(document,'$.target')=?)
              OR (json_extract(document,'$.kind')!='ack' AND json_extract(document,'$.sender')=?)
              OR (json_extract(document,'$.kind') IN ('dispatch','cancel','input') AND json_extract(document,'$.target')=?))""",
            (group_id,instance,instance,instance))]
    for message in messages:
        try:
            key = message['target']+'/'+message['id']+'.json'
            media.retire('messages/'+key)
            with comm.transaction() as db:db.execute('DELETE FROM communication_archive_queue WHERE id=?',(message['id'],))
        except (OSError,ValueError) as exc:
            comm.transport_error='Cloud history update pending: '+str(exc)
