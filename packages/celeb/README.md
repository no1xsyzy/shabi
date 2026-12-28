# celeb

An actor runtime for Shabi. Import `BaseActor`, `task` and `pooled` from `celeb.actor`.
Use `Theatre` from `celeb.theatre` to load a trusted TOML file and run its actors.

Declare top-level actors in named tables such as `[actors.library]`. Theatre
loads them in declaration order and uses the name as the default ID. Access
the instance with `theatre.actors["library"]`. The matching table in
`celeb.override.toml` overrides individual fields. Arrays are replaced in full.

The host, top-level actors and nested actors share one ID namespace per Theatre.
Define each actor once. In pooled fields, refer to an existing actor by its ID
string. A second table with the same ID raises an error showing both paths.

Each dialogue connects a named `Voice` on
one actor to a compatible `Ear` on another. Define the ports on each instance and
send from a managed task so the receiver can finish starting.

```toml
[[dialogues]]
voice = "sender.announcements"
ear = "listener.inbox"
```

The CLI accepts `python -m celeb -c path.toml` or `python -m celeb path.toml`.
Without a path it looks for `celeb.toml`. Use `Theatre.load(path, local=False)`
to skip local TOML overrides and the adjacent `.env` file in tests.
