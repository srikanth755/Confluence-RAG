# Connect Render PostgreSQL to VS Code with SQLTools

## 1. Install the VS Code extensions

1. Open VS Code.
2. Press **Ctrl + Shift + X** to open Extensions.
3. Search for **SQLTools** (publisher: Matheus Teixeira) and install it.
4. Search for **SQLTools PostgreSQL/Cockroach Driver** and install it.
5. Open the **SQLTools** sidebar (database icon).

## 2. Create a connection

1. In SQLTools, choose **Add New Connection**.
2. Select **PostgreSQL**.
3. Add the below to Preferences:Open User Settings JSON.

"sqltools.connections": [
        {
            "name": "confluence-db",
            "driver": "PostgreSQL",
            "server": "<your-endpoint>",
            "port": 5432,
            "database": "ragdb",
            "username": "postgres",
            "askForPassword": true,
            "pgOptions": {
                "ssl": {
                    "rejectUnauthorized": false
                }
            }
        }
    ]