# Bundled Applications

Applications that ship with Octopus (`docs/plans/apps-in-the-conversation.md`
§7). Each directory here is one app's source, named by its slug and listed in
`server/bundled_apps.py`'s `BUNDLED_APPS`.

- Served read-only from the install at `/apps/<id>/`, where `<id>` is the
  account's own row for the app — every account gets one row per bundled app.
- Changed by changing it here and upgrading Octopus; never by an agent's build
  turn. A user who wants to change one forks it into an ordinary app.
- Static: no `start.sh`. An app reads the account's data through `/api/*` with
  the token it is opened with (the `octopus_app_token` cookie on `/apps`).
- An `octopus.json` declares its linkable pages, as any app's does.
