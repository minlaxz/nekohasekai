# Only admin actions persist Mesh settings

Under [#123](https://github.com/minlaxz/nekohasekai/issues/123) for [#122](https://github.com/minlaxz/nekohasekai/issues/122), only the authenticated Mesh key and Mesh routing admin actions may save Mesh settings. Profile URL parameters apply to one fetch. Saving a device's overrides would let one device change every other device's next profile. A successful fetch still records the Last fetch timestamp. Neither successful nor rejected profile requests write the query string or its values to SQLite.

Uvicorn and reverse proxy access logs may contain full URLs, including the user's credentials and device overrides. Restrict access to these logs and redact query strings before sharing them.

User import and User export exclude the Mesh key and all Mesh routing defaults. This removes a second way to set Mesh credentials and routes, at the cost of compatibility with earlier exports. Import rejects files containing Mesh columns before adding any users and identifies the columns to remove, even if all values are blank. A full backup including Mesh settings requires the database.

This decision supersedes [ADR 0006](0006-sqlite-user-store-csv-import.md)'s statement that User export includes every secret. Its SQLite storage and atomic import decisions still apply.
