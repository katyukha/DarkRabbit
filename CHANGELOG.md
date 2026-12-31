# Changelog

## Release 18.0.1.7.0 (2026-Dec-31 22:20:42)

### Updated addons

- `test_dark_rabbit` (18.0.0.2.11 -> 18.0.0.2.12)
- `dark_rabbit` (18.0.0.8.2 -> 18.0.0.8.3)


## Release 18.0.1.6.0 (2026-Dec-23 17:25:12)

### Updated addons

- `test_dark_rabbit` (18.0.0.2.5 -> 18.0.0.2.11)
- `dark_rabbit` (18.0.0.7.4 -> 18.0.0.8.2)

### Notable changes

#### Addon `dark_rabbit`

##### Version 0.8.2
- [IMP] Incoming events: the consumer stores messages in batches of up to 50 per transaction instead of one by one, so it keeps up with much higher message rates. Messages are acknowledged only after their batch is committed. If a batch cannot be stored together, its messages are stored one by one, so one bad message does not hold back the others.
- [IMP] Incoming events: when the consumer cannot store a batch, for example because it lost its database connection, it reconnects to RabbitMQ, which delivers the unacknowledged messages again. A batch whose acknowledgement does not reach RabbitMQ is stored again.
- [ADD] API: `dark.rabbit.event.store_messages` stores several messages in one call.

##### Version 0.8.1
- [ADD] Incoming events: the sender of the message (App ID) is stored on the event, shown in the list and on the form, and can be searched. It comes from the message properties; when they have none, a handler can declare where to find it in the message body with the new `app_id_path` argument of `dark_rabbit_handler`.
- [ADD] Outgoing messages: the App ID (the sender), so receivers know who sent the message. It is set on the connection, or passed with the new `app_id` argument of `shout_into_darkness`, which takes precedence. The outgoing event stores the App ID it is sent with.

##### Version 0.8.0
- [IMP] Incoming events: the consumer only stores the event and acknowledges the message. A new background service, the processor, runs the handlers of stored events in batches of up to 50 events per transaction, and at most 5 seconds per batch. Events are handled in the order they were stored: one batch at a time per database, even with several servers. Events get a state (pending, done, failed, or unhandled when their queue has no handler), the time their handler finished and how long it took. Existing events become done, or failed if they had an error.
- [IMP] The processor logs a summary of the events it processed, at most once a minute and only when it processed some: how many and how many failed, events per second, time spent in handlers, the slowest event and the longest time an event waited.
- [IMP] API: `dark.rabbit.event.handle_message` is renamed to `store_message` and no longer runs the handler. To run the handler of a stored event right away (for example in tests), call `_process()` on the event. `handle_message_failed` is removed: a message that cannot be stored as it is is stored as a failed event by `store_message` itself.
- [IMP] API: the `error` flag of incoming events is replaced by `state`: failed events have `state = 'failed'`, with the error in `error_msg`. The "Error" and "No error" filters and grouping by error are replaced by the state ones.



## Release 18.0.1.5.0 (2026-Dec-07 12:26:09)

### Updated addons

- `test_dark_rabbit` (18.0.0.2.2 -> 18.0.0.2.5)
- `dark_rabbit` (18.0.0.7.0 -> 18.0.0.7.4)

### Notable changes

#### Addon `dark_rabbit`

##### Version 0.7.1
- [FIX] Incoming events: on a serialization failure, a deadlock or a lock that is not available the event is handled again in a new transaction (up to 5 tries with a short random pause) instead of being marked as failed at once



## Release 18.0.1.4.0 (2026-Sep-02 16:07:09)

### Updated addons

- `test_dark_rabbit` (18.0.0.2.1 -> 18.0.0.2.2)
- `dark_rabbit` (18.0.0.6.1 -> 18.0.0.7.0)

