# Local file compatibility and deployment boundaries

OpenYuGi intentionally keeps collections as portable local files, not a hosted or SQL database. Existing user files and offline use are compatibility boundaries; changing them needs an explicit migration decision.

## Collection data model

The executable schema is [`Collection` in models.py](../src/core/models.py); inspect it with:

```bash
python -c "import json; from src.core.models import Collection; print(json.dumps(Collection.model_json_schema(), indent=2))"
```

Stop OpenYuGi before editing or restoring collection files: an application save can overwrite external changes. Back up user data and credentials as described in the [README](../README.md#-local-data-backups-and-offline-use).

External API integration: [route definitions](../src/api/routes.py) and [request models](../src/api/models.py). A browser session is required for protected routes. The application does not terminate TLS; configure HTTPS and secure cookies at the deployment boundary.
