# Changelog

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

