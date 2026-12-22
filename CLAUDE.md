# paybox-exporter

`paybox_exporter.py` reads PayBox's History over adb into the local db `paybox` (schema: `sql/schema.sql`). See README.md.

- The detail screen has "cancel transfer" and "share" buttons at y >= 2351, over the same spot as the bottom tab bar.
  Every tap goes through `tap()` (checks the app in front, refuses y >= 2300); never bypass it.
- The detail screen is an overlay: the list's nodes stay in the dump behind it. `transaction_header_close` tells.
- `tran_item_cl` rows clipped at an edge lack the divider (bottom) or have a shorter date node (top).
- Anything private (names, notes, internal setup) stays out of tracked files.
- `paybox_feed.py`: read-only local web server for other apps; endpoint and field names are a contract (README).
