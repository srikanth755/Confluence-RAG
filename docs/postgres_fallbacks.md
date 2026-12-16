# PostgreSQL fallbacks

How the database code behaves when something goes wrong. It covers `app/db.py` and `scripts/init_db.py`.

There is no backup database. "Fallback" here means checking early, retrying, rolling back and reporting errors clearly.

## Connection layer: `app/db.py`

| Situation | Behaviour |
|---|---|
| `SERVER_ADDRESS`, `DB_NAME`, `DB_USERNAME` or `PASSWORD` is empty | Raises an error naming the missing keys, before trying to connect |
| `PORT` is not set | Uses `5432` |
| Database cannot be reached | Makes 3 attempts, waiting up to 15 seconds in each, with 5 seconds between attempts |
| All 3 attempts fail | Prints an error and raises `PoolTimeout` |
| A pooled connection has dropped | Checks it before use and replaces it |
| A database error occurs inside `get_connection()` | Rolls back the transaction, prints the error and raises it again |
| `close_pool()` is called when no pool exists | Does nothing |

A failed attempt to create the pool is not cached, so a later call tries again.

## Schema setup: `scripts/init_db.py`

| Situation | Behaviour |
|---|---|
| A required package is missing | Says to run the script with the `conrag` Python |
| `infra/schema.sql` is missing or empty | Stops before connecting |
| Database cannot be reached | Prints what to check: the `.env` values and the RDS security group |
| The SQL is rejected | Prints the database's message and rolls back |
| An expected table is missing afterwards | Reports it and rolls back |
| Any outcome | Closes the connection pool |

The script exits with code `0` on success and `1` for the handled failures above.

## Limitations

- A wrong password is retried like a network problem, so it takes about a minute to fail.
- While the database is down, the first request in an application waits for all the attempts.
- Messages use `print`, so they have no timestamps or severity filtering.
- The connection is encrypted (`sslmode=require`), but the server's certificate is not verified.
